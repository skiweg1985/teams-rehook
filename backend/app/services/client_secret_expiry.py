"""Track when the configured Entra client secret expires.

Graph is only contacted by `refresh_client_secret_status`, which runs on a schedule and on an
explicit refresh. Everything that displays the status evaluates the stored deadline locally.
"""

from __future__ import annotations

import http.client
import json
import logging
import math
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.settings_overrides import get_effective_settings, overrides_match_database
from app.models import AuthDiagnosticSnapshot, Organization
from app.schemas import ClientSecretStatusOut
from app.security import dumps_json, ensure_utc, loads_json, utcnow
from app.services.auth_diagnostics import credential_signature

logger = logging.getLogger(__name__)

AUTH_COMPONENT_CLIENT_SECRET = "client_secret"

# How long the date may stay unknown before monitoring reports it.
UNKNOWN_GRACE_PERIOD = timedelta(hours=24)

CHECK_INTERVAL = timedelta(hours=12)
RETRY_INTERVAL = timedelta(hours=1)
STALE_AFTER = CHECK_INTERVAL * 2 + RETRY_INTERVAL
SCHEDULER_TICK_SECONDS = 300
REQUEST_TIMEOUT_SECONDS = 10
MAX_RESPONSE_BYTES = 1_000_000
DEFAULT_THROTTLE_DELAY = timedelta(minutes=15)
MAX_THROTTLE_DELAY = timedelta(hours=24)
# Tolerance for clock differences when a successful sign-in rules out an expired credential.
CLOCK_SKEW = timedelta(minutes=5)

ENTRA_ERROR_SECRET_EXPIRED = 7000222
ENTRA_ERROR_SECRET_INVALID = 7000215

OUTCOME_MATCHED = "matched"
REJECTIONS = {"secret_expired": "expired", "secret_rejected": "rejected"}

REASON_MESSAGES = {
    "not_configured": "Microsoft app credentials are incomplete.",
    "not_in_use": "No enabled delivery method uses the client secret.",
    "unchecked": "The expiration date has not been checked yet.",
    "ambiguous": "It is not clear which client secret is in use. Enter its Secret ID in Delivery settings.",
    "no_match": "The client secret could not be found on the app registration. Enter its Secret ID in Delivery settings.",
    "missing_expiration": "Microsoft Entra reports no expiration date for this client secret.",
    "secret_id_not_found": "The Secret ID in Delivery settings does not exist on the app registration.",
    "secret_id_mismatch": "The Secret ID in Delivery settings belongs to a different client secret.",
    "access_denied": "Microsoft Graph denied access to the app registration. An Entra administrator can grant Application.Read.All. Message delivery works without it.",
    "app_not_found": "The app registration was not found in the configured tenant.",
    "secret_expired": "Microsoft Entra rejected the client secret because it has expired.",
    "secret_rejected": "Microsoft Entra rejected the client secret. Check that the secret value was saved, not the Secret ID.",
    "authentication_failed": "Microsoft Entra rejected the sign-in. Check the tenant ID, client ID and client secret.",
    "throttled": "Microsoft is limiting requests. The check will be repeated later.",
    "unavailable": "Microsoft could not be reached. The check will be repeated later.",
}


VERIFICATION_MESSAGES = {
    "secret_expired": "This client secret has already expired.",
    "secret_rejected": "Microsoft Entra rejected this client secret. Check that the value is complete and belongs to the configured app. If the secret was only just created, try again shortly.",
    "authentication_failed": "Microsoft Entra rejected the sign-in with this client secret. Check the tenant ID and client ID.",
    "throttled": "Microsoft is limiting requests, so this client secret could not be tested.",
    "unavailable": "Microsoft could not be reached, so this client secret could not be tested.",
}


@dataclass(frozen=True)
class PasswordCredential:
    key_id: str
    hint: str
    starts_at: datetime | None
    expires_at: datetime | None


@dataclass(frozen=True)
class ExpiryRecord:
    """The part of a check that is stored. It never contains the secret, its hint or a token."""

    outcome: str
    checked_at: datetime
    key_id: str = ""
    expires_at: datetime | None = None
    last_success_at: datetime | None = None
    retry_after: datetime | None = None
    unknown_since: datetime | None = None
    # Set once Entra has rejected the secret, until it is accepted again.
    rejection: Literal["", "expired", "rejected"] = ""


class LookupFailure(Exception):
    def __init__(self, outcome: str, *, retry_after: datetime | None = None):
        super().__init__(outcome)
        self.outcome = outcome
        self.retry_after = retry_after


class _HttpFailure(Exception):
    def __init__(self, status: int, retry_after: str | None, error_codes: list[int]):
        super().__init__(f"HTTP {status}")
        self.status = status
        self.retry_after = retry_after
        self.error_codes = error_codes


_refresh_lock = threading.Lock()


# --- Evaluation -------------------------------------------------------------------------------


def client_secret_status(db: Session, settings: Settings, *, now: datetime | None = None) -> ClientSecretStatusOut:
    """Return the current status from stored data only."""
    now = now or utcnow()
    inactive_reason = _inactive_reason(settings)
    if inactive_reason:
        return ClientSecretStatusOut(
            state="inactive", reason=inactive_reason, message=REASON_MESSAGES[inactive_reason]
        )
    record = _load_record(db, _signature(settings))
    return evaluate_record(
        record,
        now=now,
        warning_period=timedelta(days=settings.client_secret_warning_days),
        critical_period=timedelta(days=settings.client_secret_critical_days),
    )


def evaluate_record(
    record: ExpiryRecord | None, *, now: datetime, warning_period: timedelta, critical_period: timedelta
) -> ClientSecretStatusOut:
    if record is None:
        return ClientSecretStatusOut(state="unknown", reason="unchecked", message=REASON_MESSAGES["unchecked"])
    if record.rejection and record.expires_at is not None and record.expires_at > now:
        # The secret has stopped working earlier than expected, so the days left would be misleading.
        record = replace(record, expires_at=None)

    failed = record.outcome != OUTCOME_MATCHED
    outdated = record.last_success_at is not None and now - record.last_success_at > STALE_AFTER
    days_remaining = None
    if record.expires_at is not None:
        remaining = record.expires_at - now
        days_remaining = math.floor(remaining / timedelta(days=1) * 100) / 100
        state = _state_for_remaining(remaining, warning_period, critical_period)
    else:
        state = "unknown"
    if record.rejection and state != "expired":
        state = record.rejection

    return ClientSecretStatusOut(
        state=state,
        reason=record.outcome if failed else "",
        message=REASON_MESSAGES.get(record.outcome, "") if failed else "",
        expires_at=record.expires_at,
        days_remaining=days_remaining,
        last_checked_at=record.checked_at,
        last_success_at=record.last_success_at,
        stale=record.expires_at is not None and (failed or outdated),
        unknown_since=record.unknown_since if state == "unknown" else None,
        secret_id=record.key_id,
    )


def _state_for_remaining(remaining: timedelta, warning_period: timedelta, critical_period: timedelta) -> str:
    if remaining <= timedelta(0):
        return "expired"
    if remaining <= critical_period:
        return "critical"
    if remaining <= warning_period:
        return "warning"
    return "ok"


def _inactive_reason(settings: Settings) -> str:
    if not all(
        value.strip()
        for value in (settings.ms_app_tenant_id, settings.ms_app_client_id, settings.ms_app_client_secret)
    ):
        return "not_configured"
    bot_uses_secret = settings.bot_framework_enabled and settings.bot_delivery_mode_normalized == "real"
    if not bot_uses_secret and not settings.graph_lookup_enabled:
        return "not_in_use"
    return ""


# --- Verification before saving ---------------------------------------------------------------


def verify_client_secret(settings: Settings, client_secret: str) -> str:
    """Sign in with a secret that has not been saved yet. Return the reason if that fails."""
    if not settings.ms_app_tenant_id.strip() or not settings.ms_app_client_id.strip():
        return ""
    candidate = settings.model_copy(update={"ms_app_client_secret": client_secret})
    try:
        _request_access_token(candidate, now=utcnow())
    except LookupFailure as failure:
        return failure.outcome
    return ""


# --- Refresh ----------------------------------------------------------------------------------


def refresh_client_secret_status(bind: Any, *, force: bool = True) -> None:
    """Look up the expiration date and store the result.

    Without `force`, nothing happens until the stored check is due. No database transaction is open
    while Microsoft is contacted, so a slow response cannot block message delivery.
    """
    with _refresh_lock:
        for _ in range(2):
            settings = get_effective_settings()
            if _inactive_reason(settings):
                return
            signature = _signature(settings)
            with Session(bind) as db:
                # A replica with outdated settings would keep overwriting the result of the others.
                if not force and not overrides_match_database(db):
                    return
                previous = _load_record(db, signature)
            now = utcnow()
            if previous is not None:
                if previous.retry_after is not None and now < previous.retry_after:
                    return
                if not force and now < _next_check_at(previous):
                    return
            record = _check(settings, previous, now=now)
            if record.expires_at is None:
                record = replace(record, unknown_since=(previous and previous.unknown_since) or now)
            else:
                record = replace(record, unknown_since=None)
            # The credentials may have been replaced while the request was running.
            if _signature(get_effective_settings()) == signature:
                _store_record(bind, signature, record)
                return


def _next_check_at(record: ExpiryRecord) -> datetime:
    if record.outcome == OUTCOME_MATCHED:
        return record.checked_at + CHECK_INTERVAL
    return record.checked_at + RETRY_INTERVAL


def _check(settings: Settings, previous: ExpiryRecord | None, *, now: datetime) -> ExpiryRecord:
    known = previous or ExpiryRecord(outcome="unchecked", checked_at=now)
    try:
        access_token = _request_access_token(settings, now=now)
    except LookupFailure as failure:
        return replace(
            known,
            outcome=failure.outcome,
            checked_at=now,
            retry_after=failure.retry_after,
            rejection=REJECTIONS.get(failure.outcome, known.rejection),
        )

    # Signing in proves the secret still works, so a stored deadline in the past belongs to another one.
    known = replace(known, rejection="")
    if known.expires_at is not None and known.expires_at <= now - CLOCK_SKEW:
        known = replace(known, key_id="", expires_at=None, last_success_at=None)

    try:
        credentials = _request_password_credentials(access_token, settings.ms_app_client_id, now=now)
    except LookupFailure as failure:
        return replace(known, outcome=failure.outcome, checked_at=now, retry_after=failure.retry_after)

    outcome, credential = match_credential(
        credentials,
        client_secret=settings.ms_app_client_secret,
        secret_id=settings.ms_app_client_secret_id,
        known_key_id=known.key_id,
        now=now,
    )
    if credential is None:
        return ExpiryRecord(outcome=outcome, checked_at=now)
    return ExpiryRecord(
        outcome=outcome,
        checked_at=now,
        key_id=credential.key_id,
        expires_at=credential.expires_at,
        last_success_at=now,
    )


def match_credential(
    credentials: list[PasswordCredential],
    *,
    client_secret: str,
    secret_id: str = "",
    known_key_id: str = "",
    now: datetime,
) -> tuple[str, PasswordCredential | None]:
    """Identify the credential that belongs to a secret which has just been used to sign in.

    Credentials outside their validity period cannot be the one in use. The hint only covers the
    first three characters, so it counts only when no other valid credential could match too.
    """
    if secret_id:
        pinned = next((item for item in credentials if item.key_id == secret_id.lower()), None)
        if pinned is None:
            return "secret_id_not_found", None
        if (pinned.hint and not client_secret.startswith(pinned.hint)) or not _is_valid_at(pinned, now):
            return "secret_id_mismatch", None
        return _matched(pinned)

    candidates = [
        item
        for item in credentials
        if _is_valid_at(item, now) and (not item.hint or client_secret.startswith(item.hint))
    ]
    # The secret has not changed since the last match, so a newly added credential cannot be in use.
    known = next((item for item in candidates if known_key_id and item.key_id == known_key_id), None)
    if known is not None:
        return _matched(known)
    if not candidates:
        return "no_match", None
    if len(candidates) > 1 or not candidates[0].hint:
        return "ambiguous", None
    return _matched(candidates[0])


def _matched(credential: PasswordCredential) -> tuple[str, PasswordCredential]:
    return (OUTCOME_MATCHED if credential.expires_at is not None else "missing_expiration"), credential


def _is_valid_at(credential: PasswordCredential, now: datetime) -> bool:
    if credential.expires_at is not None and credential.expires_at <= now - CLOCK_SKEW:
        return False
    return credential.starts_at is None or credential.starts_at <= now + CLOCK_SKEW


# --- Microsoft requests -----------------------------------------------------------------------


def _request_access_token(settings: Settings, *, now: datetime) -> str:
    form = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": settings.ms_app_client_id,
            "client_secret": settings.ms_app_client_secret,
            "scope": settings.graph_scope,
        }
    ).encode("utf-8")
    tenant = urllib.parse.quote(settings.ms_app_tenant_id, safe="")
    request = urllib.request.Request(
        f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
        data=form,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        body = _request_json(request)
    except _HttpFailure as failure:
        if ENTRA_ERROR_SECRET_EXPIRED in failure.error_codes:
            raise LookupFailure("secret_expired") from None
        if ENTRA_ERROR_SECRET_INVALID in failure.error_codes:
            raise LookupFailure("secret_rejected") from None
        raise _temporary_failure(failure, now=now) or LookupFailure("authentication_failed") from None
    access_token = body.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise LookupFailure("unavailable")
    return access_token


def _request_password_credentials(access_token: str, client_id: str, *, now: datetime) -> list[PasswordCredential]:
    app_id = urllib.parse.quote(client_id.replace("'", "''"), safe="")
    request = urllib.request.Request(
        f"https://graph.microsoft.com/v1.0/applications(appId='{app_id}')?$select=passwordCredentials",
        headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
        method="GET",
    )
    try:
        body = _request_json(request)
    except _HttpFailure as failure:
        if failure.status == 404:
            raise LookupFailure("app_not_found") from None
        raise _temporary_failure(failure, now=now) or LookupFailure("access_denied") from None
    items = body.get("passwordCredentials")
    if not isinstance(items, list):
        raise LookupFailure("unavailable")
    return [_parse_credential(item) for item in items if isinstance(item, dict)]


def _request_json(request: urllib.request.Request) -> dict[str, Any]:
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            body = json.loads(response.read(MAX_RESPONSE_BYTES))
    except urllib.error.HTTPError as exc:
        raise _HttpFailure(exc.code, exc.headers.get("Retry-After") if exc.headers else None, _error_codes(exc)) from None
    except (OSError, http.client.HTTPException, ValueError):
        raise LookupFailure("unavailable") from None
    if not isinstance(body, dict):
        raise LookupFailure("unavailable")
    return body


def _error_codes(exc: urllib.error.HTTPError) -> list[int]:
    try:
        codes = json.loads(exc.read(MAX_RESPONSE_BYTES)).get("error_codes")
    except (OSError, http.client.HTTPException, ValueError, AttributeError):
        return []
    return [code for code in codes if isinstance(code, int)] if isinstance(codes, list) else []


def _temporary_failure(failure: _HttpFailure, *, now: datetime) -> LookupFailure | None:
    if failure.status == 429:
        delay = _retry_delay(failure.retry_after, now=now) or DEFAULT_THROTTLE_DELAY
        return LookupFailure("throttled", retry_after=now + delay)
    if failure.status >= 500 or failure.status == 408:
        delay = _retry_delay(failure.retry_after, now=now)
        return LookupFailure("unavailable", retry_after=now + delay if delay else None)
    return None


def _retry_delay(value: str | None, *, now: datetime) -> timedelta | None:
    if not value:
        return None
    try:
        delay = timedelta(seconds=min(int(value), int(MAX_THROTTLE_DELAY.total_seconds())))
    except (ValueError, OverflowError):
        try:
            delay = ensure_utc(parsedate_to_datetime(value)) - now
        except (TypeError, ValueError):
            return None
    return min(delay, MAX_THROTTLE_DELAY) if delay > timedelta(0) else None


def _parse_credential(item: dict[str, Any]) -> PasswordCredential:
    hint = item.get("hint")
    return PasswordCredential(
        key_id=str(item.get("keyId") or "").lower(),
        hint=hint if isinstance(hint, str) else "",
        starts_at=_parse_datetime(item.get("startDateTime")),
        expires_at=_parse_datetime(item.get("endDateTime")),
    )


def _parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return ensure_utc(parsed).astimezone(timezone.utc)


# --- Storage ----------------------------------------------------------------------------------


def _signature(settings: Settings) -> str:
    return credential_signature(
        settings.ms_app_tenant_id,
        settings.ms_app_client_id,
        settings.ms_app_client_secret,
        settings.ms_app_client_secret_id,
        AUTH_COMPONENT_CLIENT_SECRET,
    )


def _select_snapshot(db: Session) -> tuple[str | None, AuthDiagnosticSnapshot | None]:
    # The credentials apply to the whole installation, so every view reads the same row.
    organization_id = db.scalar(select(Organization.id).order_by(Organization.created_at.asc()))
    if organization_id is None:
        return None, None
    snapshot = db.scalar(
        select(AuthDiagnosticSnapshot).where(
            AuthDiagnosticSnapshot.organization_id == organization_id,
            AuthDiagnosticSnapshot.component == AUTH_COMPONENT_CLIENT_SECRET,
        )
    )
    return organization_id, snapshot


def _load_record(db: Session, signature: str) -> ExpiryRecord | None:
    _, snapshot = _select_snapshot(db)
    if snapshot is None or snapshot.credential_signature != signature:
        return None
    payload = loads_json(snapshot.diagnostics_json, {})
    if not isinstance(payload, dict):
        return None
    checked_at = _parse_datetime(payload.get("checked_at"))
    if checked_at is None:
        return None
    return ExpiryRecord(
        outcome=snapshot.status,
        checked_at=checked_at,
        key_id=str(payload.get("key_id") or ""),
        expires_at=_parse_datetime(payload.get("expires_at")),
        last_success_at=_parse_datetime(payload.get("last_success_at")),
        retry_after=_parse_datetime(payload.get("retry_after")),
        unknown_since=_parse_datetime(payload.get("unknown_since")),
        rejection=payload["rejection"] if payload.get("rejection") in REJECTIONS.values() else "",
    )


def _store_record(bind: Any, signature: str, record: ExpiryRecord) -> None:
    for attempt in range(2):
        with Session(bind) as db:
            organization_id, snapshot = _select_snapshot(db)
            if organization_id is None:
                return
            if snapshot is None:
                snapshot = AuthDiagnosticSnapshot(
                    organization_id=organization_id, component=AUTH_COMPONENT_CLIENT_SECRET
                )
            snapshot.credential_signature = signature
            snapshot.status = record.outcome
            snapshot.message = REASON_MESSAGES.get(record.outcome, "")
            snapshot.token_checked = True
            snapshot.token_request_succeeded = record.last_success_at == record.checked_at
            snapshot.checked_at = record.checked_at
            snapshot.expires_at = record.expires_at
            snapshot.diagnostics_json = dumps_json(
                {
                    "checked_at": _isoformat(record.checked_at),
                    "key_id": record.key_id,
                    "expires_at": _isoformat(record.expires_at),
                    "last_success_at": _isoformat(record.last_success_at),
                    "retry_after": _isoformat(record.retry_after),
                    "unknown_since": _isoformat(record.unknown_since),
                    "rejection": record.rejection,
                }
            )
            db.add(snapshot)
            try:
                db.commit()
                return
            except IntegrityError:
                # Another backend replica stored the first result at the same moment.
                db.rollback()
                if attempt:
                    raise


def _isoformat(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


# --- Schedule ---------------------------------------------------------------------------------


class ClientSecretExpiryScheduler:
    def __init__(self, bind: Any, *, tick_seconds: float = SCHEDULER_TICK_SECONDS):
        self._bind = bind
        self._tick_seconds = tick_seconds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="client-secret-expiry", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                refresh_client_secret_status(self._bind, force=False)
            except Exception as exc:
                logger.warning("Client secret expiry check failed: %s", exc.__class__.__name__)
            self._stop.wait(self._tick_seconds)
