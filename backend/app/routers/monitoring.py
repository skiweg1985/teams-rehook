from __future__ import annotations

import secrets
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Header, HTTPException, status
from sqlalchemy import func, or_, select, text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.settings_overrides import get_effective_settings
from app.database import get_db
from app.models import Organization, WebhookDeliveryEvent, WebhookRoute
from app.routers.admin import _bot_readiness, _graph_lookup_readiness
from app.schemas import (
    MonitoringClientSecretOut,
    MonitoringDatabaseOut,
    MonitoringDeliveriesOut,
    MonitoringGraphReadinessOut,
    MonitoringProblemRouteOut,
    MonitoringReadinessComponentOut,
    MonitoringReadinessOut,
    MonitoringRollingWindowOut,
    MonitoringRoutesOut,
    MonitoringStatusOut,
)
from app.security import utcnow
from app.services.client_secret_expiry import UNKNOWN_GRACE_PERIOD, client_secret_status
from app.services.graph_delegated_auth import DEFAULT_DELEGATED_GRAPH_SCOPES, diagnostics_for_organization

router = APIRouter(prefix="/monitoring", tags=["monitoring"])

WINDOWS: dict[str, timedelta] = {
    "5m": timedelta(minutes=5),
    "15m": timedelta(minutes=15),
    "1h": timedelta(hours=1),
}
PROBLEM_ROUTE_LIMIT = 25
CLIENT_SECRET_CRITICAL_STATES = {"critical", "expired", "rejected"}
PRTG_SERVICE_STATE_LOOKUP = "prtg.standardlookups.wmi.diskhealth.health"
PRTG_BOOLEAN_TRUE_OK_LOOKUP = "prtg.standardlookups.boolean.statetrueok"


def require_monitoring_api_key(authorization: str | None = Header(default=None, alias="Authorization")) -> None:
    expected = get_settings().monitoring_api_key.strip()
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Monitoring API key is not configured",
        )
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token or not secrets.compare_digest(token, expected):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid monitoring API key")


@router.get("/status", response_model=MonitoringStatusOut, dependencies=[Depends(require_monitoring_api_key)])
def monitoring_status(db: Session = Depends(get_db)):
    return _build_monitoring_status(db)


@router.get("/prtg", dependencies=[Depends(require_monitoring_api_key)])
def monitoring_prtg(db: Session = Depends(get_db)):
    status_out = _build_monitoring_status(db)
    return {"prtg": {"result": _prtg_channels(status_out), "text": _prtg_text(status_out)}}


def _build_monitoring_status(db: Session) -> MonitoringStatusOut:
    settings = get_effective_settings()
    generated_at = utcnow()
    delivery_mode = settings.bot_delivery_mode_normalized
    enabled_backends = _enabled_delivery_backends(settings)
    organization_id = db.scalar(select(Organization.id).order_by(Organization.created_at.asc())) or ""
    bot_readiness = (
        _bot_readiness(db, organization_id, settings, delivery_mode)
        if settings.bot_framework_enabled
        else MonitoringReadinessComponentOut(enabled=False, ready=True, auth_status="disabled")
    )
    graph_lookup_readiness = (
        _graph_lookup_readiness(db, organization_id, settings)
        if settings.graph_lookup_enabled
        else MonitoringGraphReadinessOut(
            enabled=False,
            ready=True,
            auth_status="disabled",
            credential_source="disabled",
        )
    )
    graph_delivery_readiness = MonitoringGraphReadinessOut(
        enabled=settings.graph_delivery_enabled and settings.graph_lookup_enabled,
        ready=False,
        auth_status="unknown",
        credential_source="missing",
    )
    client_secret = MonitoringClientSecretOut(state="unknown", reason="unchecked")

    try:
        db.execute(text("SELECT 1"))
        database = MonitoringDatabaseOut(ok=True)
        if settings.graph_delivery_enabled and settings.graph_lookup_enabled:
            graph_delivery_readiness = _graph_delivery_readiness(db)
        else:
            graph_delivery_readiness = MonitoringGraphReadinessOut(
                enabled=False,
                ready=True,
                auth_status="disabled",
                credential_source="disabled",
            )
        client_secret = MonitoringClientSecretOut(
            **client_secret_status(db, settings, now=generated_at).model_dump(exclude={"secret_id"})
        )
        routes = _route_counts(db)
        rollup_routes = _route_counts(db, delivery_backends=enabled_backends)
        deliveries = _delivery_summary(db)
        rolling_windows = {label: _rolling_window(db, generated_at - window) for label, window in WINDOWS.items()}
        rollup_short_window = _rolling_window(db, generated_at - WINDOWS["5m"], delivery_backends=enabled_backends)
        problem_routes = _problem_routes(db)
    except Exception:
        database = MonitoringDatabaseOut(ok=False, message="Database check failed")
        routes = MonitoringRoutesOut()
        rollup_routes = MonitoringRoutesOut()
        deliveries = MonitoringDeliveriesOut()
        rolling_windows = {label: MonitoringRollingWindowOut() for label in WINDOWS}
        rollup_short_window = MonitoringRollingWindowOut()
        problem_routes = []

    status_value = _rollup_status(
        database_ok=database.ok,
        delivery_mode=delivery_mode,
        bot_enabled=settings.bot_framework_enabled,
        bot_ready=bot_readiness.ready,
        graph_lookup_enabled=settings.graph_lookup_enabled,
        graph_lookup_ready=graph_lookup_readiness.ready,
        graph_delivery_enabled=settings.graph_delivery_enabled and settings.graph_lookup_enabled,
        graph_delivery_ready=graph_delivery_readiness.ready,
        client_secret_state=client_secret.state,
        client_secret_unknown_too_long=_client_secret_unknown_too_long(client_secret, generated_at),
        routes=rollup_routes,
        short_window=rollup_short_window,
    )
    return MonitoringStatusOut(
        ok=status_value == "ok",
        status=status_value,
        service=settings.app_name,
        version=settings.app_version,
        generated_at=generated_at,
        database=database,
        delivery_mode=delivery_mode,
        readiness=MonitoringReadinessOut(
            bot=MonitoringReadinessComponentOut(
                enabled=settings.bot_framework_enabled,
                ready=bot_readiness.ready,
                auth_status=bot_readiness.auth_status,
            ),
            graph_lookup=MonitoringGraphReadinessOut(
                enabled=settings.graph_lookup_enabled,
                ready=graph_lookup_readiness.ready,
                auth_status=graph_lookup_readiness.auth_status,
                credential_source=graph_lookup_readiness.credential_source,
            ),
            graph_delivery=graph_delivery_readiness,
        ),
        client_secret=client_secret,
        routes=routes,
        deliveries=deliveries,
        rolling_windows=rolling_windows,
        problem_routes=problem_routes,
    )


def _prtg_channels(status_out: MonitoringStatusOut) -> list[dict[str, object]]:
    channels: list[dict[str, object]] = [
        {
            "channel": "Service State",
            "value": _prtg_service_state(status_out.status),
            "unit": "Custom",
            "customunit": "state",
            "valuelookup": PRTG_SERVICE_STATE_LOOKUP,
        },
        _prtg_boolean_channel("Database OK", status_out.database.ok),
        _prtg_boolean_channel("Bot Ready", status_out.readiness.bot.ready),
        _prtg_boolean_channel("Graph Lookup Ready", status_out.readiness.graph_lookup.ready),
        _prtg_boolean_channel("Graph Delivery Ready", status_out.readiness.graph_delivery.ready),
        _prtg_count_channel("Routes Total", status_out.routes.total),
        _prtg_count_channel("Routes Active", status_out.routes.active),
        _prtg_count_channel("Routes Inactive", status_out.routes.inactive),
        _prtg_count_channel("Routes Last Failed", status_out.routes.with_last_failure),
        _prtg_count_channel("Routes Last Rejected", status_out.routes.with_last_rejection),
        _prtg_count_channel("Routes Untested Active", status_out.routes.untested_active),
    ]
    for label in WINDOWS:
        window = status_out.rolling_windows.get(label, MonitoringRollingWindowOut())
        channels.extend(
            [
                _prtg_count_channel(f"Deliveries {label} Success", window.delivery_success_count),
                _prtg_count_channel(f"Deliveries {label} Failed", window.delivery_failure_count),
                _prtg_count_channel(f"Deliveries {label} Rejected", window.delivery_rejection_count),
                _prtg_percent_channel(f"Success Rate {label}", window.success_rate),
            ]
        )
    channels.extend(_prtg_client_secret_channels(status_out.client_secret, status_out.generated_at))
    return channels


def _client_secret_unknown_too_long(client_secret: MonitoringClientSecretOut, now: datetime) -> bool:
    return client_secret.unknown_since is not None and now - client_secret.unknown_since > UNKNOWN_GRACE_PERIOD


def _prtg_client_secret_channels(client_secret: MonitoringClientSecretOut, now: datetime) -> list[dict[str, object]]:
    if client_secret.state == "inactive":
        return []
    channels = [
        _prtg_count_channel(
            "Client Secret Expiry Known",
            int(client_secret.expires_at is not None or client_secret.state == "expired"),
        )
    ]
    # Channels without a value are left out, so an unknown date never looks like zero days left.
    unknown_too_long = _client_secret_unknown_too_long(client_secret, now)
    if client_secret.state != "unknown" or unknown_too_long:
        channels.append(
            {
                "channel": "Client Secret State",
                "value": {"ok": 0, "warning": 1, "unknown": 1}.get(client_secret.state, 2),
                "unit": "Custom",
                "customunit": "state",
                "valuelookup": PRTG_SERVICE_STATE_LOOKUP,
            }
        )
    if client_secret.days_remaining is not None:
        channels.append(
            {
                "channel": "Client Secret Days Remaining",
                "value": client_secret.days_remaining,
                "unit": "Custom",
                "customunit": "days",
                "float": 1,
                "decimalmode": "All",
            }
        )
    return channels


def _prtg_count_channel(channel: str, value: int) -> dict[str, object]:
    return {"channel": channel, "value": value, "unit": "Count"}


def _prtg_boolean_channel(channel: str, value: bool) -> dict[str, object]:
    return {
        "channel": channel,
        "value": int(value),
        "unit": "Custom",
        "customunit": "state",
        "valuelookup": PRTG_BOOLEAN_TRUE_OK_LOOKUP,
    }


def _prtg_percent_channel(channel: str, success_rate: float | None) -> dict[str, object]:
    value = 100.0 if success_rate is None else round(success_rate * 100, 1)
    return {"channel": channel, "value": value, "unit": "Percent", "float": 1, "decimalmode": "All"}


def _prtg_service_state(status_value: str) -> int:
    return {"ok": 0, "warn": 1, "crit": 2}.get(status_value, 2)


def _prtg_text(status_out: MonitoringStatusOut) -> str:
    status_label = {"ok": "OK", "warn": "warning", "crit": "critical"}.get(status_out.status, status_out.status)
    return f"{status_out.service} {status_label}: {_prtg_status_message(status_out)}{_client_secret_note(status_out)}"


def _client_secret_note(status_out: MonitoringStatusOut) -> str:
    client_secret = status_out.client_secret
    if client_secret.state == "unknown":
        if status_out.status == "warn" and _client_secret_unknown_too_long(client_secret, status_out.generated_at):
            return ""  # Already listed as the reason for the warning.
        return " The client secret expiration date is unknown."
    if client_secret.stale and client_secret.state not in {"expired", "rejected"}:
        return " The client secret expiration date could not be confirmed recently."
    return ""


def _prtg_status_message(status_out: MonitoringStatusOut) -> str:
    if status_out.status == "ok":
        return "All monitored components are ready and recent deliveries look healthy."

    details = _prtg_status_details(status_out)
    if details:
        return "; ".join(details) + "."
    return "Check the sensor channels for details."


def _prtg_status_details(status_out: MonitoringStatusOut) -> list[str]:
    routes = status_out.routes
    short_window = status_out.rolling_windows.get("5m", MonitoringRollingWindowOut())
    critical_details: list[str] = []
    if not status_out.database.ok:
        critical_details.append("the database check failed")
    if status_out.readiness.bot.enabled and not status_out.readiness.bot.ready:
        critical_details.append(f"bot delivery is not ready ({status_out.readiness.bot.auth_status})")
    if status_out.client_secret.state in CLIENT_SECRET_CRITICAL_STATES:
        critical_details.append(_client_secret_detail(status_out.client_secret))
    if status_out.status == "crit" and critical_details:
        return critical_details

    details = critical_details
    if status_out.client_secret.state == "warning":
        details.append(_client_secret_detail(status_out.client_secret))
    if _client_secret_unknown_too_long(status_out.client_secret, status_out.generated_at):
        details.append(
            "the client secret expiration date has been unknown for more than 24 hours, check it on the Delivery page"
        )
    if status_out.readiness.graph_lookup.enabled and not status_out.readiness.graph_lookup.ready:
        details.append(f"Graph lookup is not ready ({status_out.readiness.graph_lookup.auth_status})")
    if status_out.readiness.graph_delivery.enabled and not status_out.readiness.graph_delivery.ready:
        details.append(f"Graph delivery is not ready ({status_out.readiness.graph_delivery.auth_status})")
    details.extend(_prtg_route_problem_details(routes, status_out.problem_routes))
    if short_window.delivery_failure_count or short_window.delivery_rejection_count:
        details.append("recent webhook deliveries failed or were rejected in the last 5 minutes")
    return details


def _client_secret_detail(client_secret: MonitoringClientSecretOut) -> str:
    deadline = f" ({client_secret.expires_at:%Y-%m-%d %H:%M} UTC)" if client_secret.expires_at else ""
    if client_secret.state == "expired":
        return f"the Microsoft client secret has expired{deadline}, replace it in Delivery settings"
    if client_secret.state == "rejected":
        return "Microsoft Entra rejected the client secret, check it in Delivery settings"
    days = int(client_secret.days_remaining or 0)
    remaining = "less than 1 day" if days < 1 else "1 day" if days == 1 else f"{days} days"
    return f"the Microsoft client secret expires in {remaining}{deadline}, replace it in Delivery settings"


def _prtg_route_problem_details(
    routes: MonitoringRoutesOut, problem_routes: list[MonitoringProblemRouteOut]
) -> list[str]:
    details: list[str] = []
    inactive_names = _problem_route_names(
        route for route in problem_routes if not route.is_active
    )
    failed_names = _problem_route_names(
        route for route in problem_routes if route.last_delivery_status == "failed"
    )
    rejected_names = _problem_route_names(
        route for route in problem_routes if route.last_delivery_status == "rejected"
    )
    untested_names = _problem_route_names(
        route for route in problem_routes if route.is_active and route.last_delivery_status is None
    )
    if routes.inactive:
        details.append(_route_detail("route is inactive", "routes are inactive", routes.inactive, inactive_names))
    if routes.with_last_failure:
        details.append(
            _route_detail(
                "route last failed",
                "routes last failed",
                routes.with_last_failure,
                failed_names,
            )
        )
    if routes.with_last_rejection:
        details.append(
            _route_detail(
                "route was last rejected",
                "routes were last rejected",
                routes.with_last_rejection,
                rejected_names,
            )
        )
    if routes.untested_active:
        details.append(
            _route_detail(
                "active route has not been tested yet",
                "active routes have not been tested yet",
                routes.untested_active,
                untested_names,
            )
        )
    return details


def _problem_route_names(routes) -> list[str]:
    return [route.name for route in routes]


def _route_detail(singular: str, plural: str, count: int, names: list[str]) -> str:
    label = singular if count == 1 else plural
    if not names:
        return f"{count} {label}"
    return f"{count} {label}: {_format_problem_route_names(names, count)}"


def _format_problem_route_names(names: list[str], count: int) -> str:
    visible_names = names[:3]
    remaining = max(count - len(visible_names), 0)
    formatted = ", ".join(visible_names)
    if remaining:
        return f"{formatted}, and {remaining} more"
    return formatted


def _route_counts(db: Session, *, delivery_backends: set[str] | None = None) -> MonitoringRoutesOut:
    filters = []
    if delivery_backends is not None:
        filters.append(WebhookRoute.delivery_backend.in_(delivery_backends))
    total = db.scalar(select(func.count()).select_from(WebhookRoute).where(*filters)) or 0
    active = db.scalar(select(func.count()).select_from(WebhookRoute).where(*filters, WebhookRoute.is_active.is_(True))) or 0
    inactive = db.scalar(select(func.count()).select_from(WebhookRoute).where(*filters, WebhookRoute.is_active.is_(False))) or 0
    with_last_failure = (
        db.scalar(select(func.count()).select_from(WebhookRoute).where(*filters, WebhookRoute.last_delivery_status == "failed")) or 0
    )
    with_last_rejection = (
        db.scalar(select(func.count()).select_from(WebhookRoute).where(*filters, WebhookRoute.last_delivery_status == "rejected")) or 0
    )
    untested_active = (
        db.scalar(
            select(func.count())
            .select_from(WebhookRoute)
            .where(*filters, WebhookRoute.is_active.is_(True), WebhookRoute.last_delivery_status.is_(None))
        )
        or 0
    )
    return MonitoringRoutesOut(
        total=total,
        active=active,
        inactive=inactive,
        with_last_failure=with_last_failure,
        with_last_rejection=with_last_rejection,
        untested_active=untested_active,
    )


def _delivery_summary(db: Session) -> MonitoringDeliveriesOut:
    return MonitoringDeliveriesOut(
        last_success_at=_last_delivery_at(db, "delivered"),
        last_failure_at=_last_delivery_at(db, "failed"),
        last_rejection_at=_last_delivery_at(db, "rejected"),
    )


def _graph_delivery_readiness(db: Session) -> MonitoringGraphReadinessOut:
    organization_id = db.scalar(select(Organization.id).order_by(Organization.created_at.asc()))
    if not organization_id:
        return MonitoringGraphReadinessOut(
            ready=False,
            auth_status="missing",
            credential_source="missing",
        )
    diagnostics = diagnostics_for_organization(db, organization_id)
    credential_source = "delegated_service_user" if diagnostics.configured else "missing"
    missing_scopes = _missing_required_scopes(diagnostics.scopes or [])
    auth_status = diagnostics.status or "missing"
    if diagnostics.configured and auth_status == "ready" and missing_scopes:
        auth_status = "permission_warning"
    return MonitoringGraphReadinessOut(
        ready=diagnostics.configured and auth_status == "ready",
        auth_status=auth_status,
        credential_source=credential_source,
    )


def _missing_required_scopes(granted_scopes: list[str]) -> list[str]:
    granted = {scope.lower() for scope in granted_scopes}
    return [scope for scope in DEFAULT_DELEGATED_GRAPH_SCOPES if scope.lower() not in granted]


def _last_delivery_at(db: Session, status_value: str):
    return db.scalar(
        select(func.max(WebhookDeliveryEvent.created_at)).where(WebhookDeliveryEvent.status == status_value)
    )


def _rolling_window(db: Session, since, *, delivery_backends: set[str] | None = None) -> MonitoringRollingWindowOut:
    statement = (
        select(WebhookDeliveryEvent.status, func.count())
        .select_from(WebhookDeliveryEvent)
        .where(WebhookDeliveryEvent.created_at >= since)
    )
    if delivery_backends is not None:
        statement = statement.outerjoin(WebhookRoute, WebhookDeliveryEvent.route_id == WebhookRoute.id).where(
            or_(WebhookDeliveryEvent.route_id.is_(None), WebhookRoute.delivery_backend.in_(delivery_backends))
        )
    rows = db.execute(statement.group_by(WebhookDeliveryEvent.status)).all()
    counts = {str(status_value): int(count) for status_value, count in rows}
    delivered = counts.get("delivered", 0)
    failed = counts.get("failed", 0)
    rejected = counts.get("rejected", 0)
    total = delivered + failed + rejected
    return MonitoringRollingWindowOut(
        delivery_success_count=delivered,
        delivery_failure_count=failed,
        delivery_rejection_count=rejected,
        success_rate=round(delivered / total, 3) if total else None,
    )


def _problem_routes(db: Session) -> list[MonitoringProblemRouteOut]:
    routes = db.scalars(
        select(WebhookRoute)
        .where(
            (WebhookRoute.is_active.is_(False))
            | (WebhookRoute.last_delivery_status.in_(["failed", "rejected"]))
            | ((WebhookRoute.is_active.is_(True)) & (WebhookRoute.last_delivery_status.is_(None)))
        )
        .order_by(WebhookRoute.updated_at.desc())
        .limit(PROBLEM_ROUTE_LIMIT)
    ).all()
    return [
        MonitoringProblemRouteOut(
            id=route.id,
            name=route.name,
            delivery_backend=route.delivery_backend,
            is_active=route.is_active,
            last_delivery_status=route.last_delivery_status,
            last_delivery_at=route.last_delivery_at,
        )
        for route in routes
    ]


def _rollup_status(
    *,
    database_ok: bool,
    delivery_mode: str,
    bot_enabled: bool,
    bot_ready: bool,
    graph_lookup_enabled: bool,
    graph_lookup_ready: bool,
    graph_delivery_enabled: bool,
    graph_delivery_ready: bool,
    client_secret_state: str,
    client_secret_unknown_too_long: bool,
    routes: MonitoringRoutesOut,
    short_window: MonitoringRollingWindowOut,
) -> str:
    if (
        not database_ok
        or (bot_enabled and delivery_mode == "real" and not bot_ready)
        or client_secret_state in CLIENT_SECRET_CRITICAL_STATES
    ):
        return "crit"
    if (
        (graph_lookup_enabled and not graph_lookup_ready)
        or (graph_delivery_enabled and not graph_delivery_ready)
        or client_secret_state == "warning"
        or client_secret_unknown_too_long
        or routes.inactive
        or routes.with_last_failure
        or routes.with_last_rejection
        or routes.untested_active
        or short_window.delivery_failure_count
        or short_window.delivery_rejection_count
    ):
        return "warn"
    return "ok"


def _enabled_delivery_backends(settings) -> set[str]:
    backends: set[str] = set()
    if settings.bot_framework_enabled:
        backends.add("bot_framework")
    if settings.graph_delivery_enabled and settings.graph_lookup_enabled:
        backends.add("graph")
    return backends
