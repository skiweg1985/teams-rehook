from __future__ import annotations

import io
import json
import logging
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import Message
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings
from app.core.settings_overrides import (
    clear_override,
    discard_outdated_client_secret_id,
    get_effective_settings,
    load_overrides,
    reset_override_state,
    set_override,
)
from app.database import Base, get_db
from app.main import create_app
from app.models import AppSetting, AuditEvent, AuthDiagnosticSnapshot, EventLogEntry, Organization, User
from app.schemas import DeliveryAuthRefreshComponentOut
from app.security import hash_secret
from app.services import client_secret_expiry as expiry

NOW = datetime(2027, 3, 1, 12, 0, tzinfo=timezone.utc)
SECRET = "Q~z-synthetic-secret-value"
NEW_SECRET = "xyz~synthetic-replacement"
HINT = SECRET[:3]
TOKEN = "synthetic-access-token"
KEY_A = "aaaaaaaa-0000-4000-8000-000000000001"
KEY_B = "bbbbbbbb-0000-4000-8000-000000000002"
REAL_REQUEST_JSON = expiry._request_json
MONITORING = {"Authorization": "Bearer monitoring-secret"}


def iso(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def credential(key_id=KEY_A, hint=HINT, expires=timedelta(days=100), starts=timedelta(days=-100)) -> dict:
    return {
        "keyId": key_id,
        "hint": hint,
        "displayName": "synthetic-display-name",
        "startDateTime": iso(NOW + starts) if starts is not None else None,
        "endDateTime": iso(NOW + expires) if expires is not None else None,
        "secretText": None,
    }


def http_error(status: int, body: dict | None = None, headers: dict | None = None) -> urllib.error.HTTPError:
    message = Message()
    for key, value in (headers or {}).items():
        message[key] = value
    return urllib.error.HTTPError("https://example.invalid", status, "error", message, io.BytesIO(json.dumps(body or {}).encode()))


class Microsoft:
    """Answers the two requests of a check with synthetic data and records them."""

    def __init__(self):
        self.now = NOW
        self.credentials: list[dict] = [credential()]
        self.token_error: Exception | None = None
        self.graph_error: Exception | None = None
        self.token_requests = 0
        self.graph_urls: list[str] = []
        self.before_answer = lambda: None

    def urlopen(self, request, timeout):
        assert timeout == expiry.REQUEST_TIMEOUT_SECONDS
        self.before_answer()
        if request.full_url.startswith("https://login.microsoftonline.com/"):
            self.token_requests += 1
            if self.token_error:
                raise self.token_error
            return io.BytesIO(json.dumps({"access_token": TOKEN, "expires_in": 3600}).encode())
        assert request.get_header("Authorization") == f"Bearer {TOKEN}"
        self.graph_urls.append(request.full_url)
        if self.graph_error:
            raise self.graph_error
        return io.BytesIO(json.dumps({"passwordCredentials": self.credentials}).encode())

    @property
    def requests(self) -> int:
        return self.token_requests + len(self.graph_urls)


@pytest.fixture()
def microsoft(monkeypatch: pytest.MonkeyPatch, block_client_secret_requests) -> Microsoft:
    fake = Microsoft()
    monkeypatch.setattr(expiry, "_request_json", REAL_REQUEST_JSON)
    monkeypatch.setattr(urllib.request, "urlopen", fake.urlopen)
    monkeypatch.setattr(expiry, "utcnow", lambda: fake.now)
    monkeypatch.setattr("app.routers.monitoring.utcnow", lambda: fake.now)
    return fake


@pytest.fixture()
def db(tmp_path, monkeypatch: pytest.MonkeyPatch):
    for key, value in {
        "BOT_DELIVERY_MODE": "real",
        "MS_APP_TENANT_ID": "tenant",
        "MS_APP_CLIENT_ID": "client'id",
        "MS_APP_CLIENT_SECRET": SECRET,
        "MONITORING_API_KEY": "monitoring-secret",
        "SETTINGS_ENC_KEY": "test-settings-encryption-key",
        "SESSION_SECURE_COOKIE": "false",
    }.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    reset_override_state()
    # A file gives every thread its own connection. Refresh jobs run in a background thread.
    engine = create_engine(f"sqlite:///{tmp_path}/test.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    with sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)() as session:
        org = Organization(slug="default", name="Default")
        session.add(org)
        session.flush()
        session.add(
            User(
                organization_id=org.id,
                email="admin@example.com",
                display_name="Admin",
                password_hash=hash_secret("change-me-admin-password"),
                is_admin=True,
                is_active=True,
            )
        )
        session.commit()
        yield session
    get_settings.cache_clear()
    reset_override_state()


@pytest.fixture()
def client(db: Session):
    app = create_app()
    app.router.on_startup.clear()

    def override_get_db():
        with sessionmaker(bind=db.get_bind(), autoflush=False, expire_on_commit=False)() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as test_client:
        yield test_client


def refresh(db: Session, *, force: bool = True) -> None:
    expiry.refresh_client_secret_status(db.get_bind(), force=force)
    db.expire_all()


def status(db: Session, now: datetime):
    db.expire_all()
    return expiry.client_secret_status(db, get_effective_settings(), now=now)


def save(db: Session, key: str, value: str) -> None:
    set_override(db, key=key, value=value, updated_by_id=None)
    db.commit()


# --- Thresholds ---


@pytest.mark.parametrize(
    ("remaining", "state", "days"),
    [
        (timedelta(days=100), "ok", 100.0),
        (timedelta(days=30, seconds=1), "ok", 30.0),
        (timedelta(days=30), "warning", 30.0),
        (timedelta(days=7, seconds=1), "warning", 7.0),
        (timedelta(days=7), "critical", 7.0),
        (timedelta(hours=12), "critical", 0.5),
        (timedelta(seconds=1), "critical", 0.0),
        (timedelta(0), "expired", 0.0),
        (timedelta(days=-2), "expired", -2.0),
    ],
)
def test_state_uses_exact_thresholds(remaining, state, days):
    record = expiry.ExpiryRecord(outcome="matched", checked_at=NOW, expires_at=NOW + remaining, last_success_at=NOW)
    result = expiry.evaluate_record(
        record, now=NOW, warning_period=timedelta(days=30), critical_period=timedelta(days=7)
    )
    assert (result.state, result.days_remaining, result.stale) == (state, days, False)


def test_periods_can_be_changed(db, microsoft):
    microsoft.credentials = [credential(expires=timedelta(days=50))]
    refresh(db)
    requests = microsoft.requests
    assert status(db, NOW).state == "ok"
    save(db, "client_secret_warning_days", "60")
    assert status(db, NOW).state == "warning"
    save(db, "client_secret_critical_days", "50")
    assert status(db, NOW).state == "critical"
    assert microsoft.requests == requests


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("client_secret_warning_days", "7"),
        ("client_secret_critical_days", "30"),
        ("client_secret_critical_days", "0"),
        ("client_secret_warning_days", "731"),
        ("client_secret_warning_days", "soon"),
    ],
)
def test_invalid_periods_are_rejected(db, key, value):
    with pytest.raises(HTTPException) as error:
        set_override(db, key=key, value=value, updated_by_id=None)
    assert error.value.status_code == 400
    settings = get_effective_settings()
    assert (settings.client_secret_warning_days, settings.client_secret_critical_days) == (30, 7)


def test_resetting_one_period_must_keep_them_in_order(db):
    save(db, "client_secret_warning_days", "60")
    save(db, "client_secret_critical_days", "40")
    with pytest.raises(HTTPException):
        clear_override(db, key="client_secret_warning_days")
    clear_override(db, key="client_secret_critical_days")
    clear_override(db, key="client_secret_warning_days")


def test_status_is_unknown_before_the_first_check(db, microsoft):
    result = status(db, NOW)
    assert (result.state, result.reason, result.expires_at, result.days_remaining) == ("unknown", "unchecked", None, None)
    assert microsoft.requests == 0


def test_status_is_inactive_without_credentials_or_users_of_the_secret(db, microsoft, monkeypatch):
    save(db, "graph_delivery_enabled", "false")
    save(db, "graph_lookup_enabled", "false")
    assert status(db, NOW).state == "unknown"
    save(db, "bot_framework_enabled", "false")
    assert status(db, NOW).reason == "not_in_use"
    refresh(db)
    monkeypatch.setenv("MS_APP_CLIENT_SECRET", "")
    get_settings.cache_clear()
    assert (status(db, NOW).state, status(db, NOW).reason) == ("inactive", "not_configured")
    refresh(db)
    assert microsoft.requests == 0


# --- Matching ---


def test_refresh_reads_only_the_credentials_of_the_configured_app(db, microsoft):
    refresh(db)
    result = status(db, NOW)
    assert (result.state, result.secret_id, result.expires_at) == ("ok", KEY_A, NOW + timedelta(days=100))
    assert result.last_success_at == NOW
    assert microsoft.graph_urls == [
        "https://graph.microsoft.com/v1.0/applications(appId='client%27%27id')?$select=passwordCredentials"
    ]


@pytest.mark.parametrize(
    ("credentials", "outcome", "key_id"),
    [
        ([credential(KEY_A), credential(KEY_B, hint="xyz", expires=timedelta(days=700))], "matched", KEY_A),
        ([credential(KEY_A, expires=timedelta(days=-5)), credential(KEY_B)], "matched", KEY_B),
        ([credential(KEY_A, starts=timedelta(days=5)), credential(KEY_B)], "matched", KEY_B),
        ([credential(KEY_A), credential(KEY_B, expires=timedelta(days=700))], "ambiguous", ""),
        ([credential(KEY_A), credential(KEY_B, hint=None)], "ambiguous", ""),
        ([credential(KEY_A, hint=None)], "ambiguous", ""),
        ([credential(KEY_A, hint="xyz")], "no_match", ""),
        ([], "no_match", ""),
        ([credential(KEY_A, expires=None)], "missing_expiration", KEY_A),
        ([credential(KEY_A, expires=None), credential(KEY_B)], "ambiguous", ""),
    ],
)
def test_matching_never_guesses(db, microsoft, credentials, outcome, key_id):
    microsoft.credentials = credentials
    refresh(db)
    result = status(db, NOW)
    assert (result.reason or "matched", result.secret_id) == (outcome, key_id)
    assert result.state == ("ok" if outcome == "matched" else "unknown")


@pytest.mark.parametrize(
    ("credentials", "outcome"),
    [
        ([credential(KEY_A), credential(KEY_B, expires=timedelta(days=5))], "matched"),
        ([credential(KEY_A), credential(KEY_B, hint=None, expires=timedelta(days=5))], "matched"),
        ([credential(KEY_A)], "secret_id_not_found"),
        ([credential(KEY_A), credential(KEY_B, hint="xyz")], "secret_id_mismatch"),
        ([credential(KEY_A), credential(KEY_B, expires=timedelta(days=-5))], "secret_id_mismatch"),
    ],
)
def test_secret_id_selects_the_credential(db, microsoft, credentials, outcome):
    microsoft.credentials = credentials
    save(db, "ms_app_client_secret_id", KEY_B.upper())
    refresh(db)
    result = status(db, NOW)
    if outcome == "matched":
        assert (result.state, result.secret_id) == ("critical", KEY_B)
    else:
        assert (result.state, result.reason, result.expires_at) == ("unknown", outcome, None)


def test_known_match_survives_a_later_hint_collision(db, microsoft):
    refresh(db)
    microsoft.credentials = [credential(KEY_A), credential(KEY_B, expires=timedelta(days=700))]
    refresh(db)
    assert status(db, NOW).secret_id == KEY_A


def test_match_is_dropped_when_it_disappears_from_entra(db, microsoft):
    refresh(db)
    microsoft.credentials = [credential(KEY_B, hint="xyz")]
    refresh(db)
    result = status(db, NOW)
    assert (result.state, result.reason, result.expires_at) == ("unknown", "no_match", None)


def test_datetimes_with_seven_fraction_digits_are_read(db, microsoft):
    microsoft.credentials = [{"keyId": KEY_A, "hint": HINT, "endDateTime": "2027-03-08T12:00:00.1234567Z"}]
    refresh(db)
    assert status(db, NOW).expires_at == datetime(2027, 3, 8, 12, 0, 0, 123456, tzinfo=timezone.utc)


# --- Secret ID setting ---


def test_secret_id_rejects_a_pasted_secret_value(db):
    with pytest.raises(HTTPException) as error:
        set_override(db, key="ms_app_client_secret_id", value=SECRET, updated_by_id=None)
    assert error.value.status_code == 400
    assert SECRET not in str(error.value.detail)
    assert db.get(AppSetting, "ms_app_client_secret_id") is None


def test_secret_rejects_a_pasted_secret_id(db):
    save(db, "ms_app_client_secret", NEW_SECRET)
    with pytest.raises(HTTPException) as error:
        set_override(db, key="ms_app_client_secret", value=f" {KEY_A} ", updated_by_id=None)
    assert error.value.status_code == 400
    assert get_effective_settings().ms_app_client_secret == NEW_SECRET


@pytest.mark.parametrize("key", ["ms_app_tenant_id", "ms_app_client_id", "ms_app_client_secret"])
def test_secret_id_is_cleared_when_the_identity_changes(db, key):
    save(db, "ms_app_client_secret_id", KEY_A)
    save(db, key, "changed")
    assert get_effective_settings().ms_app_client_secret_id == ""


def test_secret_id_is_kept_when_the_same_secret_is_saved_again(db):
    save(db, "ms_app_client_secret_id", KEY_A)
    save(db, "ms_app_client_secret", SECRET)
    assert get_effective_settings().ms_app_client_secret_id == KEY_A


def test_secret_id_is_cleared_at_startup_after_an_environment_change(db, monkeypatch):
    save(db, "ms_app_client_secret_id", KEY_A)
    discard_outdated_client_secret_id(db)
    assert get_effective_settings().ms_app_client_secret_id == KEY_A
    monkeypatch.setenv("MS_APP_CLIENT_SECRET", NEW_SECRET)
    get_settings.cache_clear()
    load_overrides(db)
    discard_outdated_client_secret_id(db)
    assert get_effective_settings().ms_app_client_secret_id == ""


# --- Rotation ---


def test_rotation_replaces_the_deadline_without_reusing_the_old_one(db, microsoft):
    microsoft.credentials = [credential(KEY_A, expires=timedelta(days=3)), credential(KEY_B, hint="xyz", expires=timedelta(days=700))]
    refresh(db)
    assert status(db, NOW).state == "critical"

    save(db, "ms_app_client_secret", NEW_SECRET)
    result = status(db, NOW)
    assert (result.state, result.reason, result.expires_at, result.secret_id) == ("unknown", "unchecked", None, "")

    refresh(db)
    assert (status(db, NOW).state, status(db, NOW).secret_id) == ("ok", KEY_B)
    # The old credential expires unused and must stay silent.
    assert status(db, NOW + timedelta(days=4)).state == "ok"


def test_new_secret_does_not_inherit_the_deadline_when_the_lookup_fails(db, microsoft):
    refresh(db)
    save(db, "ms_app_client_secret", NEW_SECRET)
    microsoft.graph_error = http_error(403)
    refresh(db)
    result = status(db, NOW)
    assert (result.state, result.reason, result.expires_at) == ("unknown", "access_denied", None)


def test_result_is_discarded_when_the_secret_changes_during_the_request(db, microsoft):
    microsoft.credentials = [credential(KEY_A, expires=timedelta(days=3)), credential(KEY_B, hint="xyz")]
    changed = []

    def replace_secret():
        if not changed:
            changed.append(True)
            save(db, "ms_app_client_secret", NEW_SECRET)

    microsoft.before_answer = replace_secret
    refresh(db)
    assert status(db, NOW).secret_id == KEY_B


# --- Failures ---


FAILURES = {
    "outage": ("token_error", lambda: urllib.error.URLError("synthetic-detail"), "unavailable"),
    "timeout": ("graph_error", lambda: TimeoutError("synthetic-detail"), "unavailable"),
    "server_error": ("graph_error", lambda: http_error(503), "unavailable"),
    "denied": ("graph_error", lambda: http_error(403, {"error": {"message": "synthetic-detail"}}), "access_denied"),
    "missing_app": ("graph_error", lambda: http_error(404), "app_not_found"),
    "throttled": ("graph_error", lambda: http_error(429, headers={"Retry-After": "120"}), "throttled"),
    "sign_in": ("token_error", lambda: http_error(400, {"error_codes": [90002]}), "authentication_failed"),
    "wrong_secret": ("token_error", lambda: http_error(401, {"error_codes": [7000215]}), "secret_rejected"),
}


@pytest.mark.parametrize("name", FAILURES)
def test_failure_without_stored_date_is_unknown(db, microsoft, name):
    attribute, error, reason = FAILURES[name]
    setattr(microsoft, attribute, error())
    refresh(db)
    result = status(db, NOW)
    state = "rejected" if name == "wrong_secret" else "unknown"
    assert (result.state, result.reason, result.days_remaining, result.last_success_at) == (state, reason, None, None)
    assert result.last_checked_at == NOW


@pytest.mark.parametrize("name", FAILURES)
def test_failure_keeps_the_stored_date_and_recovers(db, microsoft, name):
    refresh(db)
    attribute, error, reason = FAILURES[name]
    setattr(microsoft, attribute, error())
    microsoft.now = NOW + timedelta(days=80)
    refresh(db)
    result = status(db, microsoft.now)
    rejected = name == "wrong_secret"
    assert (result.state, result.reason, result.stale) == ("rejected" if rejected else "warning", reason, not rejected)
    # A rejected secret no longer works, so its remaining lifetime is not shown.
    assert (result.last_success_at, result.expires_at) == (NOW, None if rejected else NOW + timedelta(days=100))
    # The deadline keeps running locally while Microsoft stays unreachable.
    assert status(db, NOW + timedelta(days=94)).state == ("rejected" if rejected else "critical")
    assert status(db, NOW + timedelta(days=100)).state == "expired"

    setattr(microsoft, attribute, None)
    microsoft.now += timedelta(hours=1)
    refresh(db)
    result = status(db, microsoft.now)
    assert (result.reason, result.stale, result.last_success_at) == ("", False, microsoft.now)


@pytest.mark.parametrize("cached", [True, False])
def test_expired_secret_is_reported_with_and_without_stored_date(db, microsoft, cached):
    if cached:
        refresh(db)
    microsoft.now = NOW + timedelta(days=101)
    microsoft.token_error = http_error(401, {"error_codes": [7000222]})
    refresh(db)
    result = status(db, microsoft.now)
    assert (result.state, result.reason) == ("expired", "secret_expired")
    assert result.expires_at == (NOW + timedelta(days=100) if cached else None)

    # A later outage does not hide the confirmed expiration.
    microsoft.token_error = urllib.error.URLError("synthetic-detail")
    refresh(db)
    assert status(db, microsoft.now).state == "expired"


def test_secret_expired_before_the_stored_date_shows_no_days_left(db, microsoft):
    refresh(db)
    microsoft.token_error = http_error(401, {"error_codes": [7000222]})
    refresh(db)
    result = status(db, NOW)
    assert (result.state, result.expires_at, result.days_remaining) == ("expired", None, None)


def test_successful_sign_in_disproves_a_stored_deadline_in_the_past(db, microsoft):
    refresh(db)
    microsoft.now = NOW + timedelta(days=101)
    microsoft.graph_error = http_error(403)
    refresh(db)
    result = status(db, microsoft.now)
    assert (result.state, result.expires_at) == ("unknown", None)


def test_stored_date_is_marked_stale_when_checks_stop(db, microsoft):
    refresh(db)
    assert status(db, NOW + expiry.STALE_AFTER).stale is False
    assert status(db, NOW + expiry.STALE_AFTER + timedelta(seconds=1)).stale is True


# --- Schedule ---


def test_scheduled_checks_are_bounded(db, microsoft):
    for minutes in range(0, 24 * 60, 5):
        microsoft.now = NOW + timedelta(minutes=minutes)
        refresh(db, force=False)
    assert (microsoft.token_requests, len(microsoft.graph_urls)) == (2, 2)


def test_scheduled_retries_after_failures_are_bounded(db, microsoft):
    microsoft.graph_error = http_error(403)
    for minutes in range(0, 6 * 60, 5):
        microsoft.now = NOW + timedelta(minutes=minutes)
        refresh(db, force=False)
    assert len(microsoft.graph_urls) == 6


def test_explicit_refresh_respects_retry_after(db, microsoft):
    microsoft.graph_error = http_error(429, headers={"Retry-After": "600"})
    refresh(db)
    microsoft.graph_error = None
    microsoft.now = NOW + timedelta(seconds=599)
    refresh(db)
    assert status(db, microsoft.now).reason == "throttled"
    microsoft.now = NOW + timedelta(seconds=600)
    refresh(db)
    assert status(db, microsoft.now).state == "ok"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("nonsense", None),
        ("0", None),
        ("-5", None),
        ("30", timedelta(seconds=30)),
        ("999999999999999999", timedelta(hours=24)),
        ("Mon, 01 Mar 2027 12:10:00 GMT", timedelta(minutes=10)),
    ],
)
def test_retry_after_parsing(value, expected):
    assert expiry._retry_delay(value, now=NOW) == expected


def test_scheduler_survives_errors_and_hides_details(monkeypatch, caplog):
    calls = []

    def failing(bind, *, force):
        calls.append(force)
        if len(calls) == 3:
            scheduler.stop()
        raise RuntimeError(f"detail {SECRET}")

    monkeypatch.setattr(expiry, "refresh_client_secret_status", failing)
    scheduler = expiry.ClientSecretExpiryScheduler(SimpleNamespace(), tick_seconds=0)
    with caplog.at_level(logging.WARNING):
        scheduler._run()
    assert calls == [False, False, False]
    assert "RuntimeError" in caplog.text and SECRET not in caplog.text


def test_no_transaction_is_open_while_microsoft_is_contacted(tmp_path, db, microsoft):
    engine = create_engine(f"sqlite:///{tmp_path}/app.db", connect_args={"timeout": 0})
    Base.metadata.create_all(bind=engine)
    with Session(engine) as session:
        session.add(Organization(slug="default", name="Default"))
        session.commit()

    def write_from_elsewhere():
        with Session(engine) as session:
            session.add(AuditEvent(actor_type="system", action="synthetic"))
            session.commit()

    microsoft.before_answer = write_from_elsewhere
    expiry.refresh_client_secret_status(engine)
    # A new engine stands for a restarted process that only has the stored data.
    engine.dispose()
    with Session(create_engine(f"sqlite:///{tmp_path}/app.db")) as session:
        assert expiry.client_secret_status(session, get_effective_settings(), now=NOW).state == "ok"


def test_scheduled_check_is_skipped_while_another_replica_has_newer_settings(db, microsoft):
    # Written directly, as another replica would do it: this process does not notice the change.
    db.add(AppSetting(key="ms_app_client_id", value="changed-elsewhere"))
    db.commit()
    refresh(db, force=False)
    assert microsoft.requests == 0
    load_overrides(db)
    refresh(db, force=False)
    assert microsoft.requests == 2


# --- Refresh job ---


@pytest.fixture()
def delivery_job(client, microsoft, monkeypatch):
    """Run refresh jobs with stubbed delivery checks. `during_bot_check` runs in the middle of a job."""
    hooks = SimpleNamespace(during_bot_check=lambda: None)
    done = DeliveryAuthRefreshComponentOut(status="refreshed", message="")

    def bot_check(*args):
        hooks.during_bot_check()
        return done

    monkeypatch.setattr("app.routers.admin._refresh_bot_delivery_token", bot_check)
    monkeypatch.setattr("app.routers.admin._refresh_graph_lookup_token", lambda *args: done)
    monkeypatch.setattr("app.routers.admin._refresh_graph_delivery_token", lambda *args: done)
    headers = login(client)

    def start(query: str = "") -> str:
        response = client.post(f"/api/v1/admin/delivery-auth/refresh{query}", headers=headers)
        assert response.status_code == 202
        return response.json()["job_id"]

    def finish(job_id: str) -> dict:
        for _ in range(200):
            body = client.get(f"/api/v1/admin/delivery-auth/refresh/{job_id}", headers=headers).json()
            if body["status"] in {"completed", "failed"}:
                return body
            time.sleep(0.02)
        raise AssertionError("Refresh job did not complete")

    hooks.start, hooks.finish = start, finish
    return hooks


def test_job_repeats_when_the_secret_is_replaced_while_it_runs(db, microsoft, delivery_job):
    microsoft.credentials = [credential(KEY_A, expires=timedelta(days=3)), credential(KEY_B, hint="xyz")]
    changed = []

    def rotate():
        if not changed:
            changed.append(True)
            with Session(db.get_bind()) as session:
                save(session, "ms_app_client_secret", NEW_SECRET)

    delivery_job.during_bot_check = rotate
    body = delivery_job.finish(delivery_job.start())
    assert body["ok"] is True
    assert (body["readiness"]["client_secret"]["state"], body["readiness"]["client_secret"]["secret_id"]) == ("ok", KEY_B)


def test_automatic_refreshes_only_check_when_due(db, microsoft, delivery_job):
    for minutes in (0, 15, 30, 45):
        microsoft.now = NOW + timedelta(minutes=minutes)
        delivery_job.finish(delivery_job.start("?automatic=true"))
    assert len(microsoft.graph_urls) == 1
    delivery_job.finish(delivery_job.start())
    assert len(microsoft.graph_urls) == 2


def test_manual_refresh_joining_an_automatic_one_still_checks(db, microsoft, delivery_job):
    refresh(db)
    running, joined = threading.Event(), threading.Event()

    def wait_for_click():
        running.set()
        assert joined.wait(5)

    delivery_job.during_bot_check = wait_for_click
    job_id = delivery_job.start("?automatic=true")
    assert running.wait(5)
    assert len(microsoft.graph_urls) == 1
    assert delivery_job.start() == job_id
    joined.set()
    delivery_job.finish(job_id)
    assert len(microsoft.graph_urls) == 2


def test_database_error_in_the_check_does_not_stop_the_other_checks(db, microsoft, delivery_job, monkeypatch):
    def locked(*args):
        raise OperationalError("synthetic-statement", {}, Exception("database is locked"))

    monkeypatch.setattr(expiry, "_store_record", locked)
    body = delivery_job.finish(delivery_job.start())
    assert (body["status"], body["ok"]) == ("completed", True)
    assert (body["client_secret"]["status"], body["bot_delivery"]["status"]) == ("failed", "refreshed")
    assert "synthetic-statement" not in json.dumps(body)


# --- API ---


def login(client: TestClient) -> dict[str, str]:
    response = client.post("/api/v1/auth/login", json={"email": "admin@example.com", "password": "change-me-admin-password"})
    assert response.status_code == 200
    return {"X-CSRF-Token": response.json()["csrf_token"]}


def channels(client: TestClient) -> tuple[dict, str]:
    body = client.get("/api/v1/monitoring/prtg", headers=MONITORING).json()["prtg"]
    return {item["channel"]: item for item in body["result"]}, body["text"]


@pytest.mark.parametrize(
    ("remaining", "state", "prtg_state", "text"),
    [
        (timedelta(days=100), "ok", 0, None),
        (timedelta(days=30), "warning", 1, "the Microsoft client secret expires in 30 days (2027-03-31 12:00 UTC)"),
        (timedelta(days=7), "critical", 2, "the Microsoft client secret expires in 7 days (2027-03-08 12:00 UTC)"),
        (timedelta(hours=5), "critical", 2, "the Microsoft client secret expires in less than 1 day"),
        (timedelta(minutes=-1), "expired", 2, "the Microsoft client secret has expired (2027-03-01 11:59 UTC)"),
    ],
)
def test_delivery_json_and_prtg_agree(client, db, microsoft, monkeypatch, remaining, state, prtg_state, text):
    monkeypatch.setattr(
        "app.routers.monitoring._bot_readiness", lambda *args: SimpleNamespace(ready=True, auth_status="ready")
    )
    microsoft.now = NOW - timedelta(days=1)
    microsoft.credentials = [credential(expires=remaining)]
    refresh(db)
    microsoft.now = NOW
    requests = microsoft.requests

    headers = login(client)
    for _ in range(3):
        delivery = client.get("/api/v1/admin/readiness", headers=headers).json()["client_secret"]
        monitoring = client.get("/api/v1/monitoring/status", headers=MONITORING).json()
        prtg, prtg_text = channels(client)
    assert microsoft.requests == requests

    assert delivery.pop("secret_id") == KEY_A
    assert delivery == monitoring["client_secret"]
    assert delivery["state"] == state
    assert prtg["Client Secret State"]["value"] == prtg_state
    assert prtg["Client Secret Days Remaining"]["value"] == delivery["days_remaining"]
    assert prtg["Client Secret Expiry Known"]["value"] == 1
    assert (text in prtg_text) if text else ("client secret" not in prtg_text)


def test_unknown_date_is_not_zero_days_in_prtg(client, db, microsoft):
    microsoft.graph_error = http_error(403)
    refresh(db)
    prtg, _ = channels(client)
    assert prtg["Client Secret Expiry Known"]["value"] == 0
    assert "Client Secret Days Remaining" not in prtg
    assert "Client Secret State" not in prtg


@pytest.mark.parametrize("stored", [True, False])
def test_rejected_secret_is_reported_as_critical(client, db, microsoft, monkeypatch, stored):
    monkeypatch.setattr(
        "app.routers.monitoring._bot_readiness", lambda *args: SimpleNamespace(ready=True, auth_status="ready")
    )
    if stored:
        refresh(db)
    microsoft.token_error = http_error(401, {"error_codes": [7000215]})
    refresh(db)
    # A later outage does not hide the rejection.
    microsoft.token_error = urllib.error.URLError("synthetic-detail")
    refresh(db)
    body = client.get("/api/v1/monitoring/status", headers=MONITORING).json()
    assert (body["status"], body["client_secret"]["state"]) == ("crit", "rejected")
    prtg, text = channels(client)
    assert (prtg["Service State"]["value"], prtg["Client Secret State"]["value"]) == (2, 2)
    assert prtg["Client Secret Expiry Known"]["value"] == 0
    assert "Client Secret Days Remaining" not in prtg
    assert "Microsoft Entra rejected the client secret, check it in Delivery settings" in text


def test_prtg_text_mentions_an_unconfirmed_date(client, db, microsoft):
    refresh(db)
    microsoft.graph_error = http_error(403)
    refresh(db)
    assert channels(client)[1].endswith(" The client secret expiration date could not be confirmed recently.")


def test_existing_prtg_channels_keep_name_order_and_shape(client, db, microsoft):
    refresh(db)
    body = client.get("/api/v1/monitoring/prtg", headers=MONITORING).json()["prtg"]["result"]
    windows = [f"{prefix}" for label in ("5m", "15m", "1h") for prefix in (
        f"Deliveries {label} Success", f"Deliveries {label} Failed", f"Deliveries {label} Rejected", f"Success Rate {label}")]
    assert [item["channel"] for item in body] == [
        "Service State", "Database OK", "Bot Ready", "Graph Lookup Ready", "Graph Delivery Ready", "Routes Total",
        "Routes Active", "Routes Inactive", "Routes Last Failed", "Routes Last Rejected", "Routes Untested Active",
        *windows, "Client Secret Expiry Known", "Client Secret State", "Client Secret Days Remaining",
    ]


@pytest.mark.parametrize(("days", "expected"), [(100, "ok"), (20, "warn"), (5, "crit")])
def test_expiry_raises_the_service_state_but_not_readiness(client, db, microsoft, monkeypatch, days, expected):
    monkeypatch.setattr(
        "app.routers.monitoring._bot_readiness", lambda *args: SimpleNamespace(ready=True, auth_status="ready")
    )
    monkeypatch.setattr(
        "app.routers.monitoring._graph_lookup_readiness",
        lambda *args: SimpleNamespace(ready=True, auth_status="ready", credential_source="ms_app"),
    )
    save(db, "graph_delivery_enabled", "false")
    microsoft.credentials = [credential(expires=timedelta(days=days))]
    refresh(db)
    body = client.get("/api/v1/monitoring/status", headers=MONITORING).json()
    assert body["status"] == expected
    assert all(component["ready"] for component in body["readiness"].values())


def test_unknown_expiry_does_not_change_a_healthy_service_state(client, db, microsoft, monkeypatch):
    monkeypatch.setattr(
        "app.routers.monitoring._bot_readiness", lambda *args: SimpleNamespace(ready=True, auth_status="ready")
    )
    save(db, "graph_delivery_enabled", "false")
    save(db, "graph_lookup_enabled", "false")
    microsoft.graph_error = http_error(403)
    refresh(db)
    prtg, text = channels(client)
    assert prtg["Service State"]["value"] == 0
    assert text.endswith("look healthy. The client secret expiration date is unknown.")


def test_date_unknown_for_more_than_a_day_is_a_warning(client, db, microsoft, monkeypatch):
    monkeypatch.setattr(
        "app.routers.monitoring._bot_readiness", lambda *args: SimpleNamespace(ready=True, auth_status="ready")
    )
    save(db, "graph_delivery_enabled", "false")
    save(db, "graph_lookup_enabled", "false")

    def service_state():
        body = client.get("/api/v1/monitoring/status", headers=MONITORING).json()
        prtg, text = channels(client)
        return body["status"], prtg["Service State"]["value"], prtg.get("Client Secret State", {}).get("value"), text

    # A known date does not become unknown during an outage.
    refresh(db)
    microsoft.graph_error = http_error(503)
    microsoft.now = NOW + timedelta(days=3)
    refresh(db)
    assert service_state()[:3] == ("ok", 0, 0)

    microsoft.graph_error = None
    microsoft.credentials = [credential(KEY_B), credential("cccccccc-0000-4000-8000-000000000003")]
    refresh(db)
    lost_at = microsoft.now
    # Later attempts with another reason do not restart the period.
    microsoft.now = lost_at + timedelta(hours=24)
    microsoft.graph_error = http_error(403)
    refresh(db)
    assert service_state()[:3] == ("ok", 0, None)
    microsoft.now += timedelta(seconds=1)
    *state, text = service_state()
    assert state == ["warn", 1, 1]
    assert text == (
        "Teams Rehook warning: the client secret expiration date has been unknown for more than 24 hours,"
        " check it on the Delivery page."
    )

    microsoft.graph_error = None
    microsoft.credentials = [credential()]
    refresh(db)
    assert service_state()[:3] == ("ok", 0, 0)
    assert status(db, microsoft.now).unknown_since is None


# --- Verification before saving ---


def put_secret(client: TestClient, headers: dict, value: str = NEW_SECRET, **extra):
    return client.put("/api/v1/admin/settings/ms_app_client_secret", headers=headers, json={"value": value, **extra})


def test_working_secret_is_saved(client, db, microsoft):
    headers = login(client)
    assert put_secret(client, headers).status_code == 200
    assert (get_effective_settings().ms_app_client_secret, microsoft.token_requests) == (NEW_SECRET, 1)


@pytest.mark.parametrize(
    "error",
    [
        http_error(401, {"error_codes": [7000215]}),
        http_error(401, {"error_codes": [7000222]}),
        http_error(400, {"error_codes": [90002]}),
        http_error(429),
        urllib.error.URLError("synthetic-detail"),
    ],
)
def test_failing_secret_is_only_saved_after_confirmation(client, db, microsoft, error):
    headers = login(client)
    microsoft.token_error = error
    response = put_secret(client, headers)
    assert response.status_code == 409
    assert NEW_SECRET not in response.text and "synthetic-detail" not in response.text
    assert get_effective_settings().ms_app_client_secret == SECRET
    assert db.get(AppSetting, "ms_app_client_secret") is None

    assert put_secret(client, headers, confirmed=True).status_code == 200
    assert (get_effective_settings().ms_app_client_secret, microsoft.token_requests) == (NEW_SECRET, 1)
    audit = db.scalars(select(AuditEvent).where(AuditEvent.action == "settings.override.set")).all()
    assert len(audit) == 1 and "skipped" in str(vars(audit[0])) and NEW_SECRET not in str(vars(audit[0]))


def test_invalid_secret_is_rejected_without_contacting_microsoft(client, db, microsoft):
    headers = login(client)
    assert put_secret(client, headers, KEY_A, confirmed=True).status_code == 400
    assert put_secret(client, headers, " ").status_code == 400
    assert microsoft.requests == 0


def test_first_secret_can_be_saved_before_the_tenant_is_known(client, db, microsoft, monkeypatch):
    monkeypatch.setenv("MS_APP_TENANT_ID", "")
    get_settings.cache_clear()
    assert put_secret(client, login(client)).status_code == 200
    assert microsoft.requests == 0


def test_nothing_sensitive_is_stored_logged_or_returned(client, db, microsoft, caplog):
    with caplog.at_level(logging.DEBUG):
        headers = login(client)
        refresh(db)
        responses = [
            client.get("/api/v1/admin/readiness", headers=headers).text,
            client.get("/api/v1/admin/settings", headers=headers).text,
            client.get("/api/v1/monitoring/status", headers=MONITORING).text,
            client.get("/api/v1/monitoring/prtg", headers=MONITORING).text,
        ]
        for error in (http_error(403, {"error": {"message": "synthetic-detail"}}), urllib.error.URLError("synthetic-detail")):
            microsoft.graph_error = error
            refresh(db)
            responses.append(client.get("/api/v1/admin/readiness", headers=headers).text)
    db.expire_all()
    stored = [
        f"{row.status} {row.message} {row.diagnostics_json} {row.credential_signature}"
        for row in db.scalars(select(AuthDiagnosticSnapshot))
    ]
    stored += [str(vars(row)) for row in db.scalars(select(EventLogEntry))]
    everything = "\n".join([*responses, *stored, caplog.text])
    for forbidden in (SECRET, HINT, TOKEN, "synthetic-display-name", "synthetic-detail", '"hint"', "passwordCredentials"):
        assert forbidden not in everything
    assert KEY_A not in responses[2] + responses[3]
