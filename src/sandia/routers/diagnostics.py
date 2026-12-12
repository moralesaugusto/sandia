import asyncio
import time
from datetime import datetime

from fastapi import APIRouter, Depends, Request

from ..config import Settings, get_settings
from ..config_store import load_live_config
from ..devices import build_devices
from ..dhcpd.backend import get_backend, load_current_leases, load_lease_records
from ..diagnostics import (
    Confidence,
    DiagnosticResult,
    Finding,
    Status,
    diagnose_client,
    diagnose_server,
    load_dhcp_events,
    log_source_label,
    scan_config,
)
from ..diagnostics.dhcp_log import EVENT_KINDS, DhcpEvent
from ..dns import shame
from ..dns.querylog import load_dns_queries
from ..i18n import _
from ..models import User
from ..rendering import render
from ..security import require_login
from ..wall_of_shame import (
    DEFAULT_WINDOW,
    TIME_WINDOWS,
    top_abandoned,
    top_ip_changers,
    top_nak_devices,
)
from .dns import client_macs, client_names

router = APIRouter()


@router.get("/diagnostics")
async def diagnostics_home(
    request: Request,
    user: User = Depends(require_login),
    settings: Settings = Depends(get_settings),
):
    config = load_live_config(settings)
    return render(request, "diagnostics/index.html", user=user, subnets=config.subnets)


@router.get("/diagnostics/server")
async def server_diagnostics(
    request: Request,
    user: User = Depends(require_login),
    settings: Settings = Depends(get_settings),
):
    result = await diagnose_server(settings)
    return render(request, "diagnostics/result.html", user=user, result=result, back_url="/diagnostics", back_label=_("Diagnostics"))


@router.get("/diagnostics/anomalies")
async def anomaly_scan(
    request: Request,
    user: User = Depends(require_login),
    settings: Settings = Depends(get_settings),
):
    config = load_live_config(settings)
    findings = scan_config(config, load_current_leases(settings), get_backend(settings).listening_interfaces(settings))
    if not findings:
        findings = [Finding(Status.HEALTHY, _("No anomalies found"), "", Confidence.CONFIRMED)]
    result = DiagnosticResult(title=_("Configuration anomalies"), target_description=str(settings.dhcpd_conf_path), findings=findings)
    return render(request, "diagnostics/result.html", user=user, result=result, back_url="/diagnostics", back_label=_("Diagnostics"))


@router.get("/diagnostics/wall-of-shame")
async def wall_of_shame_page(
    request: Request,
    user: User = Depends(require_login),
    settings: Settings = Depends(get_settings),
    window: str = DEFAULT_WINDOW,
):
    if window not in TIME_WINDOWS:
        window = DEFAULT_WINDOW

    config = load_live_config(settings)
    current_leases = load_current_leases(settings)
    lease_history = load_lease_records(settings)
    events, log_unavailable = load_dhcp_events(settings)
    devices = build_devices(config, current_leases, lease_history, events)
    now = datetime.now()

    naks = [] if log_unavailable else top_nak_devices(events, devices, now, window)
    ip_changes = top_ip_changers(lease_history, devices, now, window)
    abandoned = top_abandoned(lease_history, devices, config, now, window)
    dns = await asyncio.to_thread(_dns_shame, settings, window) if settings.dns_enabled else None

    return render(
        request,
        "diagnostics/wall_of_shame.html",
        user=user,
        window=window,
        naks=naks,
        ip_changes=ip_changes,
        abandoned=abandoned,
        dns=dns,
        log_unavailable=log_unavailable,
        has_lease_history=bool(lease_history),
    )


def _dns_shame(settings: Settings, window: str) -> dict:
    """The DNS cards: rankings over the query log for the chosen window."""
    queries, unavailable = load_dns_queries(settings)
    queries = shame.in_window(queries, window, time.time())
    macs = client_macs(settings)
    return {
        "unavailable": unavailable,
        "total": len(queries),
        "blocked": shame.top_blocked_clients(queries),
        "chatty": shame.top_chatty_clients(queries),
        "repeaters": shame.top_repeaters(queries),
        "failures": shame.top_failure_clients(queries),
        "names": client_names(settings),
        "macs": macs,
        "period": {"24h": "24h", "7d": "7d"}.get(window, ""),  # the query log's quick period for the same window
    }


# The log tail can hold tens of thousands of events; the table shows the
# newest matches only - narrow with the filters to see older ones.
MAX_EVENT_ROWS = 500


def _filter_events(events: list[DhcpEvent], kind: str, q: str) -> list[DhcpEvent]:
    if kind:
        events = [event for event in events if event.kind == kind]
    if q:
        needle = q.lower()
        events = [
            event
            for event in events
            if needle in event.raw.lower()
            or needle in (event.ip or "")
            or needle in (event.mac or "")
            or needle in (event.hostname or "").lower()
        ]
    return events


def _events_context(settings: Settings, kind: str, q: str) -> dict:
    events, log_unavailable = load_dhcp_events(settings)
    matched = _filter_events(events, kind, q)
    return {
        "events": list(reversed(matched[-MAX_EVENT_ROWS:])),
        "total": len(matched),
        "max_rows": MAX_EVENT_ROWS,
        "log_unavailable": log_unavailable,
        "log_path": log_source_label(settings),
    }


@router.get("/diagnostics/events")
async def event_log_page(
    request: Request,
    user: User = Depends(require_login),
    settings: Settings = Depends(get_settings),
    kind: str = "",
    q: str = "",
):
    return render(
        request,
        "diagnostics/events.html",
        user=user,
        kind=kind,
        q=q,
        kinds=[*EVENT_KINDS, "OTHER"],
        **_events_context(settings, kind, q),
    )


@router.get("/diagnostics/events/table")
async def event_log_table(
    request: Request,
    user: User = Depends(require_login),
    settings: Settings = Depends(get_settings),
    kind: str = "",
    q: str = "",
):
    return render(request, "diagnostics/_events_table.html", user=user, **_events_context(settings, kind, q))


@router.get("/diagnostics/client")
async def client_diagnostics(
    request: Request,
    user: User = Depends(require_login),
    settings: Settings = Depends(get_settings),
    mac: str = "",
    ip: str = "",
    hostname: str = "",
):
    config = load_live_config(settings)
    leases = load_current_leases(settings)
    events, log_unavailable = load_dhcp_events(settings)

    result = diagnose_client(
        config,
        leases,
        events,
        log_unavailable,
        mac=mac or None,
        ip=ip or None,
        hostname=hostname or None,
        logs_requests=get_backend(settings).logs_requests,
    )
    return render(request, "diagnostics/result.html", user=user, result=result, back_url="/diagnostics", back_label=_("Diagnostics"))
