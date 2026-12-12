import asyncio
import time

from fastapi import APIRouter, Depends, Request
from sqlmodel import Session, select

from ..config import Settings, get_settings
from ..config_store import load_live_config
from ..db import get_session
from ..devices import DeviceStatus, build_devices
from ..dhcpd import apply as apply_module
from ..dhcpd.backend import load_current_leases, load_lease_records
from ..diagnostics import load_dhcp_events
from ..dns import lists, speed
from ..dns.config_file import parse_dns_config
from ..dns.ctrl import UnboundControlError
from ..dns.querylog import load_dns_queries
from ..dns.stats import SEGMENTS, log_history, read_stats, summarize
from ..dns.target import dns_target
from ..memory import usage as memory_usage
from ..models import AuditLog, User
from ..rendering import render
from ..security import require_login
from ..utilization import subnet_utilization, utilization_level

router = APIRouter()


@router.get("/")
async def dashboard(
    request: Request,
    user: User = Depends(require_login),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    config = load_live_config(settings)
    leases = load_current_leases(settings)
    subnet_rows = []
    for subnet in config.subnets:
        used, total = subnet_utilization(subnet, leases)
        subnet_rows.append({"subnet": subnet, "used": used, "total": total, "level": utilization_level(used, total)})

    status = await apply_module.service_status(settings)
    recent_audit = [(entry, _audit_dot(entry.action)) for entry in session.exec(select(AuditLog).order_by(AuditLog.timestamp.desc()).limit(10)).all()]

    lease_history = load_lease_records(settings)
    events, _ = load_dhcp_events(settings)
    devices = build_devices(config, leases, lease_history, events)
    problem_device_count = sum(1 for device in devices if device.status == DeviceStatus.PROBLEM)

    dns = await _dns_summary(settings) if settings.dns_enabled else None
    memory = await memory_usage(settings, settings.dhcp_enabled, bool(settings.dns_enabled))

    return render(
        request,
        "dashboard.html",
        dns=dns,
        memory=memory,
        user=user,
        subnet_rows=subnet_rows,
        service_status=status,
        recent_audit=recent_audit,
        lease_count=len(leases),
        active_lease_count=sum(1 for lease in leases if lease.is_active),
        reservation_count=len(config.all_hosts),
        at_risk_count=sum(1 for row in subnet_rows if row["total"] and row["used"] / row["total"] >= 0.9),
        device_count=len(devices),
        problem_device_count=problem_device_count,
    )


def _audit_dot(action: str) -> str:
    """Colour of the dot in front of an audit entry: failures red, removals
    and resets amber, logins grey, everything else a change that worked."""
    if action.endswith("_failed"):
        return "bg-red-400"
    if action in ("login", "logout"):
        return "bg-slate-500"
    if any(word in action for word in ("delete", "clear", "reset", "disable", "rollback", "remove")):
        return "bg-amber-400"
    return "bg-emerald-400"


async def _dns_summary(settings: Settings) -> dict:
    """What the dashboard shows about DNS; every part is optional because
    Unbound may be stopped or its statistics unreachable."""
    info = {"status": await apply_module.service_status(settings, dns_target(settings)), "summary": None, "error": None}
    try:
        info["summary"] = summarize(await read_stats(settings))
    except UnboundControlError as exc:
        info["error"] = str(exc)
    queries, _unavailable = await asyncio.to_thread(load_dns_queries, settings)
    hour = time.time() - 3600
    recent = [q for q in queries if q.epoch >= hour]
    info["hour_queries"] = len(recent)
    info["hour_blocked"] = sum(1 for q in recent if q.blocked_by)
    info["answer"] = speed.answer_times(queries, hour)
    buckets = log_history(queries, hour)
    info["mix"] = {part: sum(b[part] for b in buckets) for part in SEGMENTS}
    try:
        fastest = min(((rtt, server) for server, rtt in (await speed.read_speeds(settings)).items() if rtt < speed.TIMEOUT_MS), default=None)
    except UnboundControlError:
        fastest = None
    info["fastest"] = fastest
    text = settings.unbound_conf_path.read_text() if settings.unbound_conf_path.exists() else ""
    config = parse_dns_config(text) if text.strip() else None
    info["names"] = lists.blocked_names(settings, config) if config else 0
    info["custom_rules"] = len(config.rules) if config else 0
    return info
