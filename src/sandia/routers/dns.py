import asyncio
import ipaddress
import re
import time
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse
from sqlmodel import Session, delete

from .. import advanced, oui_cache
from ..audit import log_action
from ..config import UNBOUND_LOG_FILE, Settings, get_settings
from ..config_store import load_live_config
from ..db import get_session
from ..dhcpd.apply import (
    disable_service,
    enable_service,
    restart_service,
    service_status,
    validate_text,
)
from ..dhcpd.backend import load_current_leases, load_lease_records
from ..dhcpd.parser import ParseError
from ..diff import unified_diff_lines
from ..dns import (
    certs,
    leasesync,
    lists,
    querydb,
    retention,
    rules,
    services,
    speed,
    upstreams,
)
from ..dns.config_file import parse_dns_config, render_dns_config
from ..dns.ctrl import UnboundControlError, run_control
from ..dns.health import check_dns
from ..dns.model import (
    BLOCK_MODES,
    RECORD_TYPES,
    ZONE_SUFFIX,
    Blocklist,
    DnsConfig,
    Record,
)
from ..dns.options import GROUPS, OPTIONS, validate_option
from ..dns.probe import QTYPES, ProbeError, probe
from ..dns.querydb import load_dns_queries
from ..dns.querylog import (
    STATUSES,
    facets,
    filter_queries,
    top,
)
from ..dns.stats import SEGMENTS, history, log_history, read_stats, summarize
from ..dns.target import dns_target
from ..errors import MissingComponent
from ..i18n import _
from ..models import DnsStatSample, DnsUpstreamSample, User
from ..pending_changes import propose_change
from ..rendering import render, set_flash
from ..security import require_login, require_role
from ..vendors import lookup_vendor

PAGE_SIZES = advanced.CHOICES["page_size"]
PERIODS = {"15m": 900, "1h": 3600, "24h": 86400, "7d": 7 * 86400}


def _moment(text: str) -> float | None:
    """A datetime-local value (server time) as epoch seconds; None when empty or invalid."""
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _window(last: str, since: str, until: str) -> tuple[float | None, float | None]:
    """The period to show: explicit from/to times win over a quick period."""
    start, end = _moment(since), _moment(until)
    if start is None and last in PERIODS:
        start = time.time() - PERIODS[last]
    return start, end
RANGES = {"1h": 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400, "90d": 90 * 86400}


def _require_dns(
    settings: Settings = Depends(get_settings), user: User = Depends(require_login)
) -> None:
    if not settings.dns_enabled:
        raise MissingComponent("dns", user)


router = APIRouter(prefix="/dns", dependencies=[Depends(_require_dns)])


def _live_text(settings: Settings) -> str:
    path = settings.unbound_conf_path
    return path.read_text() if path.exists() else ""


def _load(settings: Settings) -> DnsConfig:
    text = _live_text(settings)
    config = parse_dns_config(text) if text.strip() else DnsConfig()
    lists.offer_defaults(settings, config)
    return config


def _service_labels(settings: Settings) -> dict[str, tuple[str, str]]:
    """Domain of a blocked or detected service -> (service name, category
    id), to label the queries it matched. The name is the service id when
    the service list cannot be read; the category is "" when it is unknown.
    Only services in use now are mapped: a domain a custom rule also covers
    is left to the rule."""
    try:
        config = _load(settings)
    except ParseError:
        return {}
    if not config.services and not config.detect:
        return {}
    try:
        catalogue = services.load_catalogue(settings)
    except services.CatalogueError:
        catalogue = None
    known = catalogue.by_id() if catalogue else {}
    ruled = set()
    for line in config.rules:
        try:
            rule = rules.parse_rule(line)
        except rules.RuleError:
            continue
        if rule:
            ruled.add(rule.domain)
    return {
        domain: (known[sid].name, known[sid].group) if sid in known else (sid, "")
        for sid, domains in [*config.detect.items(), *config.services.items()]
        for domain in domains
        if domain not in ruled
    }


def _propose(
    request: Request,
    session: Session,
    settings: Settings,
    user: User,
    config: DnsConfig,
    action: str,
    detail: str,
    success: str,
    return_url: str,
):
    """Render the edited model and send the user to the Review page; an edit
    that cannot be written fails here, before review."""
    try:
        text = render_dns_config(config)
    except (ParseError, ValueError) as exc:
        log_action(session, request, user, f"{action}_failed", str(exc), success=False)
        set_flash(
            request,
            _("Apply failed ({stage}): {output}", stage="check", output=str(exc)),
            kind="error",
        )
        return RedirectResponse(return_url, status_code=303)
    return propose_change(
        request, settings, user, text, action, detail, success, return_url, target="dns"
    )


def client_names(settings: Settings) -> dict[str, str]:
    return {
        lease.ip: lease.hostname
        for lease in load_current_leases(settings)
        if lease.hostname
    }


def _reserved_macs(settings: Settings) -> dict[str, str]:
    """Reserved address -> MAC, so a client with a fixed address shows its MAC
    and vendor even when its lease is not in the lease files."""
    try:
        hosts = load_live_config(settings).all_hosts
    except (ParseError, OSError, ValueError):
        return {}
    reserved = {}
    for host in hosts:
        ip, mac = host.fixed_address, host.mac
        if ip and mac:
            try:
                reserved[str(ipaddress.ip_address(ip))] = mac
            except ValueError:  # a host name, not an address
                continue
    return reserved


def client_macs(settings: Settings) -> dict[str, str]:
    """Client address -> MAC: the DHCP reservations (lowest priority), the
    leases copied from another host, the lease history (oldest first), then
    the current leases. A client with none of these has no known MAC."""
    macs = _reserved_macs(settings)
    macs.update(leasesync.macs(settings))
    macs.update({lease.ip: lease.mac for lease in load_lease_records(settings) if lease.mac})
    macs.update({lease.ip: lease.mac for lease in load_current_leases(settings) if lease.mac})
    return macs


@router.get("")
async def overview(
    request: Request,
    range: str = "24h",
    user: User = Depends(require_login),
    settings: Settings = Depends(get_settings),
    session: Session = Depends(get_session),
):
    range = range if range in RANGES else "24h"
    status = await service_status(settings, dns_target(settings))
    stats_error, summary = None, None
    try:
        summary = summarize(await read_stats(settings))
    except UnboundControlError as exc:
        stats_error = str(exc)
    queries, log_unavailable = await asyncio.to_thread(load_dns_queries, settings)
    logged = len(queries)
    try:
        config = _load(settings)
        config_error = None
    except ParseError as exc:
        config, config_error = DnsConfig(), str(exc)
    since = time.time() - RANGES[range]
    series = log_history(queries, since) if range == "1h" else history(session, since)
    peak = max((b["queries"] for b in series), default=0)
    totals = {part: sum(b[part] for b in series) for part in SEGMENTS}
    # Tiles and top lists follow the range: counts from the sampled counters
    # (the log for 1h, as the graph), the rest from the log within the range.
    queries = [q for q in queries if q.epoch >= since]
    blocked = [q for q in queries if q.blocked_by]
    labels = _service_labels(settings)
    # Queries a blocked or detected service matched, per service and per category: [queries, blocked].
    per_service: dict[tuple[str, str], list[int]] = {}
    per_category: dict[str, list[int]] = {}
    for q in queries:
        label = labels.get(q.blocked_by or q.detected_by or "")
        if label:
            category = label[1] or "other"
            for counts in (per_service.setdefault((label[0], category), [0, 0]), per_category.setdefault(category, [0, 0])):
                counts[0] += 1
                counts[1] += bool(q.blocked_by)
    detected: dict[str, tuple[int, set[str]]] = {}
    for q in queries:
        if q.detected_by:
            name = labels.get(q.detected_by, (q.detected_by, ""))[0]
            count, clients = detected.get(name, (0, set()))
            detected[name] = (count + 1, clients | {q.client})
    if range == "1h":
        answered = [q for q in queries if not q.blocked_by]
        hits = sum(1 for q in answered if q.cached)
        misses = len(answered) - hits
    else:
        hits, misses = sum(b["cachehits"] for b in series), sum(b["cachemiss"] for b in series)
    return render(
        request,
        "dns/overview.html",
        user=user,
        status=status,
        summary=summary,
        stats_error=stats_error,
        config=config,
        config_error=config_error,
        series=series,
        peak=peak,
        totals=totals,
        answer=speed.answer_times(queries, since),
        range_queries=sum(b["queries"] for b in series),
        hits=hits,
        misses=misses,
        range=range,
        ranges=list(RANGES),
        log_unavailable=log_unavailable,
        logged=logged,
        window=len(queries),
        window_start=queries[0].timestamp if queries else "",
        blocked_total=len(blocked),
        top_domains=top([q for q in queries if not q.blocked_by], lambda q: q.name),
        top_blocked=top(blocked, lambda q: q.name),
        top_clients=top(queries, lambda q: q.client),
        top_detected=sorted(((name, n, len(c)) for name, (n, c) in detected.items()), key=lambda row: (-row[1], row[0]))[:10],
        detect_on=bool(config.detect),
        services_on=bool(labels),
        top_services=sorted(((name, cat, n, b) for (name, cat), (n, b) in per_service.items()), key=lambda r: (-r[2], r[0]))[:10],
        top_categories=sorted(((cat, n, b) for cat, (n, b) in per_category.items()), key=lambda r: (-r[1], r[0]))[:10],
        group_titles=services.GROUPS,
        client_names=client_names(settings),
        client_macs=client_macs(settings),
        oui_cached=oui_cache.status(settings.data_dir).cached,
    )


def _query_context(
    request: Request,
    settings: Settings,
    q: str,
    qtype: str,
    state: str,
    client: str = "",
    vendor: str = "",
    last: str = "",
    since: str = "",
    until: str = "",
    page: int = 1,
    per: int = 0,
    category: str = "",
) -> dict:
    per = per if per in PAGE_SIZES else advanced.get(settings).page_size  # 0 or unknown: the saved default
    start, end = _window(last, since, until)
    queries, unavailable = load_dns_queries(settings, start, end)
    macs = client_macs(settings)
    labels = _service_labels(settings)
    matching = filter_queries(queries, q, qtype, state, macs, lookup_vendor, client, vendor)
    if category:
        matching = [m for m in matching if (label := labels.get(m.blocked_by or m.detected_by or "")) and (label[1] or "other") == category]
    pages = max(1, -(-len(matching) // per))
    page = min(max(1, page), pages)
    return {
        "facets": facets(queries, macs, lookup_vendor),
        "queries": matching[(page - 1) * per : page * per],
        "total": len(matching),
        "page": page,
        "pages": pages,
        "per": per,
        "page_sizes": PAGE_SIZES,
        "first": (page - 1) * per + 1,
        "last_row": min(page * per, len(matching)),
        "periods": list(PERIODS),
        "server_tz": time.strftime("%Z"),
        "last": last,
        "since": since,
        "until": until,
        "log_unavailable": unavailable,
        "client_names": client_names(settings),
        "client_macs": macs,
        "oui_cached": oui_cache.status(settings.data_dir).cached,
        "labels": labels,
        "categories": sorted({label[1] or "other" for label in labels.values()}, key=list(services.GROUPS).index),
        "group_titles": services.GROUPS,
        "category": category,
    }


@router.get("/health")
async def health(
    request: Request,
    user: User = Depends(require_login),
    settings: Settings = Depends(get_settings),
):
    return render(request, "dns/_health.html", user=user, findings=await check_dns(settings))


@router.get("/speed")
async def upstream_speed(
    request: Request,
    range: str = "24h",
    user: User = Depends(require_login),
    settings: Settings = Depends(get_settings),
    session: Session = Depends(get_session),
):
    range = range if range in RANGES else "24h"
    try:
        speeds, error = await speed.read_speeds(settings), None
    except UnboundControlError as exc:
        speeds, error = {}, str(exc)
    rows = speed.rows(session, speeds, time.time() - RANGES[range])
    slowest = max((r.rtt_ms or r.average_ms or 0 for r in rows), default=0)
    return render(request, "dns/_speed.html", user=user, rows=rows, slowest=slowest, error=error, range=range, timeout_ms=speed.TIMEOUT_MS)


@router.get("/queries")
async def query_log(
    request: Request,
    q: str = "",
    qtype: str = "",
    state: str = "",
    client: str = "",
    vendor: str = "",
    last: str = "",
    since: str = "",
    until: str = "",
    page: int = 1,
    per: int = 0,
    category: str = "",
    user: User = Depends(require_login),
    settings: Settings = Depends(get_settings),
):
    context = await asyncio.to_thread(_query_context, request, settings, q, qtype, state, client, vendor, last, since, until, page, per, category)
    log_enabled = _load(settings).log_queries
    return render(
        request,
        "dns/queries.html",
        user=user,
        q=q,
        qtype=qtype,
        state=state,
        client=client,
        vendor=vendor,
        qtypes=list(QTYPES),
        states=STATUSES,
        log_enabled=log_enabled,
        log_in_journal=log_enabled and UNBOUND_LOG_FILE not in _live_text(settings),
        **context,
    )


@router.get("/queries/table")
async def query_table(
    request: Request,
    q: str = "",
    qtype: str = "",
    state: str = "",
    client: str = "",
    vendor: str = "",
    last: str = "",
    since: str = "",
    until: str = "",
    page: int = 1,
    per: int = 0,
    category: str = "",
    user: User = Depends(require_login),
    settings: Settings = Depends(get_settings),
):
    return render(
        request,
        "dns/_queries_table.html",
        user=user,
        **await asyncio.to_thread(_query_context, request, settings, q, qtype, state, client, vendor, last, since, until, page, per, category),
    )


@router.get("/client")
async def client_activity(
    request: Request,
    ip: str,
    user: User = Depends(require_login),
    settings: Settings = Depends(get_settings),
):
    """The DNS activity box on a device page: what this address asked for."""
    queries, unavailable = await asyncio.to_thread(load_dns_queries, settings)
    mine = filter_queries(queries, ip)
    mine = [q for q in mine if q.client == ip]
    return render(
        request,
        "dns/_client_activity.html",
        user=user,
        ip=ip,
        unavailable=unavailable,
        total=len(mine),
        blocked=sum(1 for q in mine if q.blocked_by),
        recent=mine[:8],
        top_names=top(mine, lambda q: q.name, 5),
    )


def _verdict(settings: Settings, config: DnsConfig, name: str) -> rules.Verdict:
    """What the rules do to a name; a block that comes from a blocked
    service names the service instead of a rule line nobody wrote."""
    verdict = rules.evaluate(name, config.enforced_rules)
    domain = verdict.rule[2:-1]
    service = next((sid for sid, domains in config.services.items() if domain in domains), None)
    if service and verdict.rule not in {line.strip() for line in config.rules}:
        try:
            catalogue = services.load_catalogue(settings)
        except services.CatalogueError:
            catalogue = None  # unreadable list: name the service by its id
        known = catalogue.by_id().get(service) if catalogue else None
        return rules.Verdict(verdict.action, _("blocked service {name}", name=known.name if known else service))
    return verdict


@router.get("/menu")
async def context_menu(
    request: Request,
    name: str = "",
    client: str = "",
    by: str = "",
    user: User = Depends(require_login),
    settings: Settings = Depends(get_settings),
):
    config = _load(settings)
    verdict = _verdict(settings, config, name) if name else None
    names = client_names(settings)
    leases = (
        {lease.ip: lease for lease in load_current_leases(settings)} if client else {}
    )
    return render(
        request,
        "dns/_menu.html",
        user=user,
        name=name,
        client=client,
        verdict=verdict,
        hostname=names.get(client),
        lease=leases.get(client),
        by=by,
        excluded=_excluded(config, client) if client else False,
        exact_exclusion=client in config.exclude,
    )


@router.post("/rules/quick")
async def quick_rule(
    request: Request,
    action: str = Form(...),
    domain: str = Form(...),
    user: User = Depends(require_role("operator")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    if action not in ("block", "allow"):
        raise HTTPException(status_code=400)
    try:
        name = rules.domain_name(domain)
    except rules.RuleError as exc:
        set_flash(request, str(exc), kind="error")
        return RedirectResponse("/dns/queries", status_code=303)
    config = _load(settings)
    # One rule per name: a new block or allow replaces an older one.
    kept = []
    for line in config.rules:
        try:
            rule = rules.parse_rule(line)
        except rules.RuleError:
            kept.append(line)
            continue
        if rule is None or rule.domain != name or rule.kind not in ("block", "allow"):
            kept.append(line)
    config.rules = [*kept, f"{'@@' if action == 'allow' else ''}||{name}^"]
    message = _("Rule added for {domain}. Configuration applied.", domain=name)
    return _propose(
        request,
        session,
        settings,
        user,
        config,
        f"dns_{action}_domain",
        name,
        message,
        "/dns/queries",
    )


def _client_entry(text: str) -> str:
    """An address or network as stored: a single address without /32 or /128."""
    network = ipaddress.ip_network(text.strip(), strict=False)
    return str(network.network_address) if network.num_addresses == 1 else str(network)


def _excluded(config: DnsConfig, client: str) -> bool:
    try:
        address = ipaddress.ip_address(client)
    except ValueError:
        return False
    return any(address in ipaddress.ip_network(entry, strict=False) for entry in config.exclude)


@router.post("/exclude")
async def exclude_save(
    request: Request,
    text: str = Form(""),
    user: User = Depends(require_role("operator")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    entries = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            entry = _client_entry(line)
        except ValueError:
            set_flash(request, _("{entry} is not an IP address or a network such as 192.168.1.0/24.", entry=line.strip()), kind="error")
            return RedirectResponse("/dns/rules", status_code=303)
        if entry not in entries:
            entries.append(entry)
    config = _load(settings)
    config.exclude = entries
    return _propose(
        request,
        session,
        settings,
        user,
        config,
        "dns_exclude",
        ", ".join(entries) or "none",
        _("Excluded clients saved. Configuration applied."),
        "/dns/rules",
    )


@router.post("/exclude/quick")
async def exclude_quick(
    request: Request,
    client: str = Form(...),
    action: str = Form(...),
    back: str = Form("/dns/queries"),
    user: User = Depends(require_role("operator")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    """Excludes one client from filtering, or filters it again (removing an
    entry for exactly that address)."""
    back = back if back in ("/dns/queries", "/dns", "/dns/rules") else "/dns/queries"
    if action not in ("exclude", "include"):
        raise HTTPException(status_code=400)
    try:
        entry = _client_entry(str(ipaddress.ip_address(client.strip())))
    except ValueError:
        set_flash(request, _("{entry} is not an IP address or a network such as 192.168.1.0/24.", entry=client), kind="error")
        return RedirectResponse(back, status_code=303)
    config = _load(settings)
    if action == "exclude":
        config.exclude = [*config.exclude, entry] if entry not in config.exclude else config.exclude
        message = _("{client} is excluded from filtering. Configuration applied.", client=entry)
    else:
        config.exclude = [e for e in config.exclude if e != entry]
        message = _("{client} is filtered again. Configuration applied.", client=entry)
    return _propose(request, session, settings, user, config, f"dns_{action}_client", entry, message, back)


@router.get("/rules")
async def rules_page(
    request: Request,
    user: User = Depends(require_login),
    settings: Settings = Depends(get_settings),
):
    config = _load(settings)
    return render(
        request,
        "dns/rules.html",
        user=user,
        text="\n".join(config.rules),
        block_mode=config.block_mode,
        block_modes=list(BLOCK_MODES),
        errors=[],
        result=None,
        exclude_text="\n".join(config.exclude),
    )


@router.post("/rules")
async def rules_save(
    request: Request,
    text: str = Form(""),
    block_mode: str = Form("nxdomain"),
    user: User = Depends(require_role("operator")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    errors = []
    for number, line in enumerate(text.splitlines(), 1):
        try:
            rules.parse_rule(line)
        except rules.RuleError as exc:
            errors.append((number, line.strip(), str(exc)))
    if errors or block_mode not in BLOCK_MODES:
        return render(
            request,
            "dns/rules.html",
            status_code=422,
            user=user,
            text=text,
            block_mode=block_mode,
            block_modes=list(BLOCK_MODES),
            errors=errors,
            result=None,
            exclude_text="\n".join(_load(settings).exclude),
        )
    config = _load(settings)
    config.rules = lines
    config.block_mode = block_mode
    return _propose(
        request,
        session,
        settings,
        user,
        config,
        "dns_rules",
        f"{len(lines)} lines",
        _("Custom rules applied. Configuration applied."),
        "/dns/rules",
    )


@router.post("/rules/test")
async def rules_test(
    request: Request,
    domain: str = Form(""),
    user: User = Depends(require_login),
    settings: Settings = Depends(get_settings),
):
    try:
        name = rules.domain_name(domain)
    except rules.RuleError as exc:
        return render(
            request,
            "dns/_rule_test.html",
            user=user,
            error=str(exc),
            name=domain,
            verdict=None,
            loaded=None,
        )
    verdict = _verdict(settings, _load(settings), name)
    loaded = None
    if verdict.action in ("blocked", "allowed", "rewritten"):
        try:
            zones = await run_control(settings, "list_local_zones")
            loaded = any(
                line.split()[:1] == [f"{name}."]
                or name.endswith("." + line.split()[0].rstrip("."))
                for line in zones.splitlines()
                if line.strip()
            )
        except UnboundControlError:
            loaded = None
    return render(
        request,
        "dns/_rule_test.html",
        user=user,
        error=None,
        name=name,
        verdict=verdict,
        loaded=loaded,
    )


@router.get("/records")
async def records_page(
    request: Request,
    name: str = "",
    value: str = "",
    user: User = Depends(require_login),
    settings: Settings = Depends(get_settings),
):
    return render(
        request,
        "dns/records.html",
        user=user,
        records=_load(settings).records,
        types=("auto", *RECORD_TYPES),
        prefill_name=name,
        prefill_value=value,
    )


@router.post("/records")
async def record_add(
    request: Request,
    name: str = Form(...),
    type: str = Form("A"),
    value: str = Form(...),
    ttl: int = Form(300),
    ptr: str | None = Form(None),
    user: User = Depends(require_role("operator")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    config = _load(settings)
    name, value = name.strip().lower(), value.strip()
    try:
        wildcard = name.startswith("*.")
        name = ("*." if wildcard else "") + rules.domain_name(name.removeprefix("*."))
    except rules.RuleError as exc:
        set_flash(request, str(exc), kind="error")
        return RedirectResponse("/dns/records", status_code=303)
    if type == "auto":
        type = ("AAAA" if ":" in value else "A") if rules.is_ip(value) else "CNAME"
    config.records = [
        r for r in config.records if not (r.name == name and r.type == type)
    ]
    config.records.append(
        Record(name, type, value, ttl, ptr is not None and type != "CNAME" and not wildcard)
    )
    return _propose(
        request,
        session,
        settings,
        user,
        config,
        "dns_record_add",
        f"{name} {type} {value}",
        _("DNS record saved. Configuration applied."),
        "/dns/records",
    )


@router.post("/records/delete")
async def record_delete(
    request: Request,
    name: str = Form(...),
    type: str = Form(...),
    user: User = Depends(require_role("operator")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    config = _load(settings)
    config.records = [
        r for r in config.records if not (r.name == name and r.type == type)
    ]
    return _propose(
        request,
        session,
        settings,
        user,
        config,
        "dns_record_delete",
        f"{name} {type}",
        _("DNS record deleted. Configuration applied."),
        "/dns/records",
    )


_SINCE_RE = re.compile(r"since (\d+)")


@router.get("/services")
async def services_page(
    request: Request,
    user: User = Depends(require_login),
    settings: Settings = Depends(get_settings),
):
    config = _load(settings)
    try:
        catalogue = services.load_catalogue(settings)
        error = ""
    except services.CatalogueError as exc:
        catalogue, error = None, str(exc)
    groups: dict[str, list] = {key: [] for key in services.GROUPS}
    known = catalogue.by_id() if catalogue else {}
    for service in catalogue.services if catalogue else []:
        groups[service.group or "other"].append(service)
    # Blocked services the catalogue no longer lists stay blocked until switched off here.
    gone = [
        services.Service(sid, sid, "", domains, 0)
        for sid, domains in sorted({**config.detect, **config.services}.items())
        if sid not in known
    ]
    groups["other"] += gone
    stale = (services.with_current_domains(config.services, catalogue), services.with_current_domains(config.detect, catalogue)) != (
        config.services,
        config.detect,
    )
    return render(
        request,
        "dns/services.html",
        user=user,
        groups={key: items for key, items in groups.items() if items},
        group_titles=services.GROUPS,
        modes={**dict.fromkeys(config.detect, "detect"), **dict.fromkeys(config.services, "block")},
        gone={s.id for s in gone},
        stale=stale,
        log_queries=config.log_queries,
        schedule=services.load_schedule(settings),
        schedules=list(lists.SCHEDULES),
        fetched=_when(catalogue.fetched) if catalogue else "",
        error=error,
        source=services.CATALOGUE_URL,
    )


@router.post("/services/catalogue")
async def services_catalogue(
    request: Request,
    user: User = Depends(require_role("operator")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    try:
        catalogue = await services.download(settings)
    except services.CatalogueError as exc:
        log_action(session, request, user, "dns_services_catalogue_failed", str(exc), success=False)
        set_flash(request, _("The service list was not updated: {error}", error=str(exc)), kind="error")
        return RedirectResponse("/dns/services", status_code=303)
    log_action(session, request, user, "dns_services_catalogue", f"{len(catalogue.services)} services")
    set_flash(request, _("Service list updated: {n} services.", n=len(catalogue.services)))
    return RedirectResponse("/dns/services", status_code=303)


@router.post("/services/schedule")
async def services_schedule(
    request: Request,
    schedule: str = Form(...),
    user: User = Depends(require_role("operator")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    if schedule not in lists.SCHEDULES:
        set_flash(request, _("Unknown schedule."), kind="error")
        return RedirectResponse("/dns/services", status_code=303)
    services.save_schedule(settings, schedule)
    log_action(session, request, user, "dns_services_schedule", schedule)
    set_flash(request, _("Update schedule saved."))
    return RedirectResponse("/dns/services", status_code=303)


@router.post("/services")
async def services_save(
    request: Request,
    user: User = Depends(require_role("operator")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    form = await request.form()
    chosen = {
        key.removeprefix("mode."): value
        for key, value in form.items()
        if key.startswith("mode.") and value in ("detect", "block")
    }
    config = _load(settings)
    try:
        catalogue = services.load_catalogue(settings)
    except services.CatalogueError as exc:
        set_flash(request, _("The service list cannot be read: {error}. Update it and try again.", error=str(exc)), kind="error")
        return RedirectResponse("/dns/services", status_code=303)
    known = catalogue.by_id() if catalogue else {}
    before = {**config.detect, **config.services}  # no longer listed: keep what was used
    blocked: dict[str, list[str]] = {}
    detected: dict[str, list[str]] = {}
    for sid, mode in sorted(chosen.items()):
        domains = known[sid].domains if sid in known else before.get(sid)
        if domains is not None:
            (blocked if mode == "block" else detected)[sid] = domains
    if (blocked, detected) == (config.services, config.detect):
        set_flash(request, _("No changes to apply."))
        return RedirectResponse("/dns/services", status_code=303)

    def mode_of(sid: str, block: dict, detect: dict) -> str:
        return "block" if sid in block else "detect" if sid in detect else "off"

    changed = [
        f"{sid} {mode_of(sid, blocked, detected)}"
        for sid in sorted(set(blocked) | set(detected) | set(before))
        if mode_of(sid, blocked, detected) != mode_of(sid, config.services, config.detect)
    ]
    config.services, config.detect = blocked, detected
    detail = ", ".join(changed) or "service list updated"
    return _propose(
        request,
        session,
        settings,
        user,
        config,
        "dns_blocked_services",
        detail,
        _("Services saved. Configuration applied."),
        "/dns/services",
    )


def _when(epoch: float | None) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(epoch)) if epoch else ""


@router.get("/blocklists")
async def blocklists_page(
    request: Request,
    user: User = Depends(require_login),
    settings: Settings = Depends(get_settings),
):
    blocklists = _load(settings).blocklists
    state = lists.load_state(settings)
    loaded: dict[str, str] = {}
    try:
        for line in (await run_control(settings, "list_auth_zones")).splitlines():
            zone, _sep, zone_state = line.partition("\t")
            loaded[zone.rstrip(".")] = zone_state.strip()
    except UnboundControlError:
        loaded = {}
    known = bool(loaded) or not blocklists
    rows = []
    for b in blocklists:
        zone_state = loaded.get(b.name, "")
        in_unbound = known and bool(zone_state) and "no serial" not in zone_state
        since = _SINCE_RE.search(zone_state)
        info = state.lists.get(b.slug) if b.managed else None
        rows.append(
            {
                "name": b.name,
                "slug": b.slug,
                "managed": b.managed,
                "title": info.title if info else b.slug,
                "url": info.url if info else b.url,
                "rules": info.rules if info else None,
                "exceptions": info.exceptions if info else 0,
                "skipped": info.skipped if info else 0,
                "updated": _when(info.updated if info else (int(since.group(1)) if since else 0)),
                "checked": _when(info.checked) if info else "",
                "message": info.message if info else "",
                "loaded": in_unbound,
                "enabled": b.enabled,
                "state_known": known,
            }
        )
    rows.sort(key=lambda row: not row["enabled"])  # disabled lists last, otherwise in file order
    return render(
        request,
        "dns/blocklists.html",
        user=user,
        rows=rows,
        schedule=state.schedule,
        schedules=list(lists.SCHEDULES),
    )


def _blocklist_error(request: Request, message: str):
    set_flash(request, message, kind="error")
    return RedirectResponse("/dns/blocklists", status_code=303)


@router.post("/blocklists")
async def blocklist_add(
    request: Request,
    name: str = Form(...),
    url: str = Form(...),
    kind: str = Form("filter"),
    user: User = Depends(require_role("operator")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    config = _load(settings)
    name = name.strip()
    try:
        url = lists.check_url(url)
    except lists.ListError as exc:
        return _blocklist_error(request, str(exc))
    if kind == "rpz":
        zone = name.lower().rstrip(".")
        config.blocklists = [b for b in config.blocklists if b.name != zone]
        config.blocklists.append(Blocklist(zone, url))
    else:
        if not name or len(name) > 60 or not name.isprintable():
            return _blocklist_error(request, _("Give the list a name of up to 60 characters."))
        state = lists.load_state(settings)
        slug = lists.slugify(name, set(state.lists) | {b.slug for b in config.blocklists})
        state.lists[slug] = lists.ListInfo(title=name, url=url)
        lists.save_state(settings, state)
        outcome = await lists.refresh(settings, slug, reload=False, force=True)
        if outcome.status == "error":
            state = lists.load_state(settings)
            state.lists.pop(slug, None)
            lists.save_state(settings, state)
            log_action(session, request, user, "dns_blocklist_add_failed", f"{name} {url}: {outcome.message}", success=False)
            return _blocklist_error(request, _("The list was not added: {error}", error=outcome.message))
        config.blocklists.append(Blocklist(slug + ZONE_SUFFIX, "", managed=True))
    return _propose(
        request,
        session,
        settings,
        user,
        config,
        "dns_blocklist_add",
        f"{name} {url}",
        _("Blocklist saved. Configuration applied."),
        "/dns/blocklists",
    )


@router.post("/blocklists/edit")
async def blocklist_edit(
    request: Request,
    name: str = Form(...),
    title: str = Form(""),
    url: str = Form(...),
    user: User = Depends(require_role("operator")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    config = _load(settings)
    target = next((b for b in config.blocklists if b.name == name), None)
    if target is None:
        raise HTTPException(status_code=404)
    try:
        url = lists.check_url(url)
    except lists.ListError as exc:
        return _blocklist_error(request, str(exc))
    if not target.managed:
        target.url = url  # an RPZ zone Unbound fetches: the URL is part of its config
        return _propose(
            request, session, settings, user, config, "dns_blocklist_edit", f"{name} {url}",
            _("Blocklist saved. Configuration applied."), "/dns/blocklists",
        )
    title = title.strip()
    if not title or len(title) > 60 or not title.isprintable():
        return _blocklist_error(request, _("Give the list a name of up to 60 characters."))
    state = lists.load_state(settings)
    info = state.lists.get(target.slug)
    if info is None:
        return _blocklist_error(request, _("Sandia has no record of this list; remove it and add it again."))
    changed = info.url != url
    info.title, info.url = title, url
    lists.save_state(settings, state)
    detail = f"{title} {url}"
    if changed:
        outcome = await lists.refresh(settings, target.slug, force=True)
        detail += f": {outcome.message}"
        log_action(session, request, user, "dns_blocklist_edit", detail, success=outcome.status != "error")
        if outcome.status == "error":
            set_flash(request, _("Saved, but the list could not be downloaded: {error}", error=outcome.message), kind="error")
            return RedirectResponse("/dns/blocklists", status_code=303)
    else:
        log_action(session, request, user, "dns_blocklist_edit", detail)
    set_flash(request, _("Blocklist saved."))
    return RedirectResponse("/dns/blocklists", status_code=303)


@router.post("/blocklists/refresh")
async def blocklist_refresh(
    request: Request,
    name: str = Form(""),
    user: User = Depends(require_role("operator")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    """Checks the source of one list (or all) and updates it if it changed."""
    config = _load(settings)
    chosen = [b for b in config.blocklists if b.enabled and (not name or b.name == name)]
    updated = same = 0
    problems: list[str] = []
    for b in chosen:
        if b.managed:
            outcome = await lists.refresh(settings, b.slug)
            if outcome.status == "updated":
                updated += 1
            elif outcome.status == "unchanged":
                same += 1
            else:
                problems.append(f"{b.slug}: {outcome.message}")
        else:
            try:
                await run_control(settings, "auth_zone_transfer", b.name)
                updated += 1
            except UnboundControlError as exc:
                problems.append(f"{b.name}: {exc}")
    lists.remove_unused(settings, {b.slug for b in config.blocklists if b.managed})
    summary = _(
        "Checked {total} list(s): {updated} updated, {same} already current, {failed} failed.",
        total=len(chosen), updated=updated, same=same, failed=len(problems),
    )
    log_action(session, request, user, "dns_blocklist_refresh", summary + " " + "; ".join(problems), success=not problems)
    set_flash(request, summary + (" " + "; ".join(problems) if problems else ""), kind="error" if problems else "success")
    return RedirectResponse("/dns/blocklists", status_code=303)


@router.post("/blocklists/schedule")
async def blocklist_schedule(
    request: Request,
    schedule: str = Form(...),
    user: User = Depends(require_role("operator")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    if schedule not in lists.SCHEDULES:
        raise HTTPException(status_code=422)
    state = lists.load_state(settings)
    state.schedule = schedule
    lists.save_state(settings, state)
    log_action(session, request, user, "dns_blocklist_schedule", schedule)
    set_flash(request, _("Update schedule saved."))
    return RedirectResponse("/dns/blocklists", status_code=303)


@router.post("/blocklists/toggle")
async def blocklist_toggle(
    request: Request,
    name: str = Form(...),
    user: User = Depends(require_role("operator")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    config = _load(settings)
    target = next((b for b in config.blocklists if b.name == name), None)
    if target is None:
        raise HTTPException(status_code=404)
    target.enabled = not target.enabled
    if target.enabled and target.managed and not lists.zone_path(settings, target.slug).exists():
        outcome = await lists.refresh(settings, target.slug, reload=False, force=True)  # first use: nothing downloaded yet
        if outcome.status == "error":
            return _blocklist_error(request, _("The list was not enabled: {error}", error=outcome.message))
    return _propose(
        request, session, settings, user, config,
        "dns_blocklist_enable" if target.enabled else "dns_blocklist_disable", name,
        _("Blocklist enabled. Configuration applied.") if target.enabled else _("Blocklist disabled. Configuration applied."),
        "/dns/blocklists",
    )


@router.post("/blocklists/delete")
async def blocklist_delete(
    request: Request,
    name: str = Form(...),
    user: User = Depends(require_role("operator")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    config = _load(settings)
    config.blocklists = [b for b in config.blocklists if b.name != name]
    lists.dismiss_default(settings, name.removesuffix(ZONE_SUFFIX))  # a removed default list is not offered again
    return _propose(
        request,
        session,
        settings,
        user,
        config,
        "dns_blocklist_delete",
        name,
        _("Blocklist removed. Configuration applied."),
        "/dns/blocklists",
    )


def _lines(text: str) -> list[str]:
    return [
        line.strip() for line in text.replace(",", "\n").splitlines() if line.strip()
    ]


async def _form_upstreams(plain: str, encrypted: str, reachable_only: bool = False):
    found = upstreams.parse_plain(plain) + await upstreams.parse_encrypted(encrypted, reachable_only)
    if plain.strip() and encrypted.strip():
        raise ValueError(
            _("Use either plain or encrypted upstream resolvers, not both: Unbound forwards all queries one way.")
        )
    return found


FASTEST_PERMIL = "900"  # Unbound's own example for "mostly the fastest servers"


async def _form_options(request: Request) -> dict[str, list[str]]:
    """The extra options from the form, keeping only those that differ from
    Unbound's default."""
    form = await request.form()
    chosen: dict[str, list[str]] = {}
    for option in OPTIONS:
        if option.key == "fast-server-permil":
            continue  # set by the upstream selection on the Upstream resolvers card
        field = f"opt__{option.key}"
        if option.kind == "bool":
            values = ["yes" if field in form else "no"]
        elif option.kind in ("networks", "domains"):
            values = _lines(str(form.get(field, "")))
        else:
            values = [str(form.get(field, "")).strip() or option.default]
        if values == ([option.default] if option.default else []):
            continue
        validate_option(option, values)
        if values:
            chosen[option.key] = values
    return chosen


@router.post("/upstreams/check")
async def upstreams_check(
    request: Request,
    upstreams_plain: str = Form(""),
    upstreams_encrypted: str = Form(""),
    provider: list[str] = Form([]),
    user: User = Depends(require_role("operator")),
    session: Session = Depends(get_session),
):
    """Tests each upstream as typed in the form (nothing is saved)."""
    try:
        servers = await _form_upstreams(upstreams_plain, upstreams.merge_providers(upstreams_encrypted, provider))
    except ValueError as exc:
        return render(request, "dns/_upstream_check.html", user=user, results=[], error=str(exc))
    results = await upstreams.check_upstreams(servers)
    log_action(
        session, request, user, "dns_upstream_check",
        f"{sum(r.ok for r in results)} of {len(results)} answered",
    )
    return render(request, "dns/_upstream_check.html", user=user, results=results, error="")


@router.post("/log/clear")
async def log_clear(
    request: Request,
    back: str = Form("/dns/queries"),
    user: User = Depends(require_role("operator")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    await asyncio.to_thread(querydb.clear, settings)
    log_action(session, request, user, "dns_log_clear", "")
    set_flash(request, _("Query log cleared."))
    return RedirectResponse(back if back == "/dns/settings" else "/dns/queries", status_code=303)


@router.post("/stats/reset")
async def stats_reset(
    request: Request,
    back: str = Form("/dns"),
    user: User = Depends(require_role("operator")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    """Resets Unbound's counters, deletes the history and hides the logged
    queries the top lists are built from."""
    destination = back if back == "/dns/settings" else "/dns"
    try:
        await run_control(settings, "stats")
    except UnboundControlError as exc:
        log_action(session, request, user, "dns_stats_reset_failed", str(exc), success=False)
        set_flash(request, _("Reset failed: {error}", error=str(exc)), kind="error")
        return RedirectResponse(destination, status_code=303)
    session.exec(delete(DnsStatSample))
    session.exec(delete(DnsUpstreamSample))
    session.commit()
    await asyncio.to_thread(querydb.clear, settings)
    log_action(session, request, user, "dns_stats_reset", "")
    set_flash(request, _("Statistics reset."))
    return RedirectResponse(destination, status_code=303)


@router.post("/retention")
async def retention_save(
    request: Request,
    days: int = Form(...),
    user: User = Depends(require_role("operator")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    if days not in retention.CHOICES:
        raise HTTPException(status_code=422)
    retention.save(settings, days)
    log_action(session, request, user, "dns_retention", f"{days} days")
    set_flash(request, _("Statistics and queries are kept for {days} days.", days=days))
    return RedirectResponse("/dns/settings", status_code=303)


@router.post("/log/move")
async def log_move(
    request: Request,
    user: User = Depends(require_role("operator")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    """Rewrites the settings file as it is, which moves query logging from
    the system journal to Unbound's own file (an install from before 1.7.2)."""
    return _propose(
        request,
        session,
        settings,
        user,
        _load(settings),
        "dns_log_file",
        UNBOUND_LOG_FILE,
        _("Unbound now writes its query log to its own file."),
        "/dns/queries",
    )


@router.post("/log/rotate")
async def log_rotate_save(
    request: Request,
    mb: int = Form(...),
    user: User = Depends(require_role("operator")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    if not 1 <= mb <= querydb.ROTATE_MAX:
        set_flash(request, _("The rotation size must be between 1 and {max} MB.", max=querydb.ROTATE_MAX), kind="error")
        return RedirectResponse("/dns/settings", status_code=303)
    querydb.save_rotate_mb(settings, mb)
    log_action(session, request, user, "dns_log_rotate", f"{mb} MB")
    set_flash(request, _("Unbound's log file is rotated at {n} MB.", n=mb))
    return RedirectResponse("/dns/settings", status_code=303)


@router.post("/cert/generate")
async def cert_generate(
    request: Request,
    names: str = Form(""),
    user: User = Depends(require_role("operator")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    """A new self-signed ECDSA P-384 certificate and key. Unbound reads them
    at start, so it is restarted when it is already serving with them."""
    extra = tuple(upstreams.split_lines(names))
    try:
        for name in extra:
            if not rules.is_ip(name):
                rules.domain_name(name)
        cert_path, _key_path = certs.generate_self_signed(settings, extra, force=True)
    except (rules.RuleError, OSError) as exc:
        set_flash(request, _("Certificate not created: {error}", error=str(exc)), kind="error")
        return RedirectResponse("/dns/settings", status_code=303)
    config = _load(settings)
    in_use = (config.dot or config.doh) and config.tls_cert == str(cert_path)
    result = await restart_service(settings, dns_target(settings)) if in_use else None
    log_action(session, request, user, "dns_cert_generate", ", ".join(extra), success=result is None or result.ok)
    if result is not None and not result.ok:
        set_flash(request, _("Certificate created, but Unbound did not restart: {error}", error=result.stderr), kind="error")
    else:
        set_flash(
            request,
            _("New certificate created and Unbound restarted.") if in_use else _("New certificate created. It is used once DNS-over-TLS or DNS-over-HTTPS is enabled."),
        )
    return RedirectResponse("/dns/settings", status_code=303)


@router.get("/settings")
async def settings_page(
    request: Request,
    user: User = Depends(require_login),
    settings: Settings = Depends(get_settings),
):
    config = _load(settings)
    active, shown_encrypted = upstreams.active_providers(config.upstreams)
    cert_path = (
        Path(config.tls_cert) if config.tls_cert else certs.cert_paths(settings)[0]
    )
    return render(
        request,
        "dns/settings.html",
        user=user,
        config=config,
        retention_days=retention.get(settings),
        retention_choices=retention.CHOICES,
        rotate_mb=querydb.rotate_mb(settings),
        rotate_presets=querydb.ROTATE_PRESETS,
        rotate_max=querydb.ROTATE_MAX,
        query_store=await asyncio.to_thread(querydb.size, settings),
        log_path=str(settings.dns_log_path),
        listen_text="\n".join(config.listen),
        access_text="\n".join(f"{subnet} {action}" for subnet, action in config.access),
        plain_text="\n".join(u.address for u in config.upstreams if not u.tls_name),
        providers=upstreams.PROVIDERS,
        active_providers=active,
        encrypted_text=shown_encrypted,
        upstream_mode="fastest" if config.options.get("fast-server-permil", ["0"])[0] != "0" else "spread",
        block_modes=list(BLOCK_MODES),
        groups=GROUPS,
        options=OPTIONS,
        values={
            o.key: config.options.get(o.key) or ([o.default] if o.default else [])
            for o in OPTIONS
        },
        cert=certs.read_cert(cert_path),
        cert_pem=certs.read_pem(cert_path),
        key_pem=certs.read_pem(Path(config.tls_key) if config.tls_key else certs.cert_paths(settings)[1])
        if user.role == "admin"
        else "",
    )


@router.post("/settings")
async def settings_save(
    request: Request,
    listen: str = Form(""),
    access: str = Form(""),
    upstreams_plain: str = Form(""),
    upstreams_encrypted: str = Form(""),
    provider: list[str] = Form([]),
    upstream_mode: str = Form("spread"),
    cache_min_ttl: int = Form(0),
    cache_max_ttl: int = Form(86400),
    msg_cache_size: str = Form("4m"),
    rrset_cache_size: str = Form("8m"),
    prefetch: str | None = Form(None),
    qname_minimisation: str | None = Form(None),
    hide_identity: str | None = Form(None),
    hide_version: str | None = Form(None),
    log_queries: str | None = Form(None),
    dot: str | None = Form(None),
    doh: str | None = Form(None),
    cert_file: UploadFile | None = None,
    key_file: UploadFile | None = None,
    user: User = Depends(require_role("operator")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    config = _load(settings)
    try:
        config.listen = _lines(listen)
        access_rows = []
        for line in _lines(access):
            subnet, _sep, action = line.partition(" ")
            access_rows.append((subnet, action.strip() or "allow"))
        config.access = access_rows
        config.upstreams = await _form_upstreams(
            upstreams_plain, upstreams.merge_providers(upstreams_encrypted, provider), True
        )
        config.options = await _form_options(request)
        if upstream_mode == "fastest":
            config.options["fast-server-permil"] = [FASTEST_PERMIL]
    except ValueError as exc:
        set_flash(request, str(exc), kind="error")
        return RedirectResponse("/dns/settings", status_code=303)
    config.cache_min_ttl, config.cache_max_ttl = cache_min_ttl, cache_max_ttl
    config.msg_cache_size, config.rrset_cache_size = (
        msg_cache_size.strip(),
        rrset_cache_size.strip(),
    )
    config.prefetch, config.qname_minimisation = (
        prefetch is not None,
        qname_minimisation is not None,
    )
    config.hide_identity, config.hide_version = (
        hide_identity is not None,
        hide_version is not None,
    )
    config.log_queries = log_queries is not None
    config.dot, config.doh = dot is not None, doh is not None
    try:
        if cert_file and key_file and cert_file.filename and key_file.filename:
            cert_path, key_path = certs.install_uploaded(
                settings, await cert_file.read(), await key_file.read()
            )
            config.tls_cert, config.tls_key = str(cert_path), str(key_path)
        elif (config.dot or config.doh) and not (config.tls_cert and config.tls_key):
            cert_path, key_path = certs.generate_self_signed(settings)
            config.tls_cert, config.tls_key = str(cert_path), str(key_path)
    except (certs.CertError, OSError) as exc:
        set_flash(request, str(exc), kind="error")
        return RedirectResponse("/dns/settings", status_code=303)
    return _propose(
        request,
        session,
        settings,
        user,
        config,
        "dns_settings",
        "DNS settings",
        _("DNS settings applied. Configuration applied."),
        "/dns/settings",
    )


@router.post("/flush")
async def flush(
    request: Request,
    domain: str = Form(""),
    user: User = Depends(require_role("operator")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    try:
        name = rules.domain_name(domain) if domain.strip() else "."
        await run_control(settings, "flush_zone", name)
    except (rules.RuleError, UnboundControlError) as exc:
        log_action(session, request, user, "dns_flush_failed", str(exc), success=False)
        set_flash(request, _("Flush failed: {error}", error=str(exc)), kind="error")
    else:
        log_action(session, request, user, "dns_flush", name)
        set_flash(
            request,
            _(
                "Cache flushed for {name}.",
                name=_("all names") if name == "." else name,
            ),
        )
    return RedirectResponse("/dns", status_code=303)


@router.post("/lookup")
async def lookup(
    request: Request,
    name: str = Form(...),
    qtype: str = Form("A"),
    user: User = Depends(require_login),
    settings: Settings = Depends(get_settings),
):
    config = _load(settings)
    # Ask the first plain loopback listener, else the first listen address.
    address = next(
        (a for a in config.listen if a in ("127.0.0.1", "::1")),
        config.listen[0] if config.listen else "127.0.0.1",
    )
    if address in ("0.0.0.0", "::"):
        address = "127.0.0.1" if address == "0.0.0.0" else "::1"
    result, error = None, None
    try:
        result = await probe(
            address.partition("@")[0],
            name.strip(),
            qtype if qtype in QTYPES else "A",
            int(address.partition("@")[2] or 53),
        )
    except (ProbeError, UnicodeError, KeyError) as exc:
        error = str(exc)
    return render(
        request,
        "dns/_lookup.html",
        user=user,
        result=result,
        error=error,
        name=name.strip(),
        qtype=qtype,
        server=address,
    )


@router.post("/service/{action}")
async def service_action(
    action: str,
    request: Request,
    user: User = Depends(require_role("operator")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    if action not in ("restart", "enable", "disable"):
        raise HTTPException(status_code=404)
    if action != "restart" and user.role != "admin":
        raise HTTPException(status_code=403, detail=_("Insufficient permissions."))
    target = dns_target(settings)
    run = {
        "restart": restart_service,
        "enable": enable_service,
        "disable": disable_service,
    }[action]
    result = await run(settings, target)
    log_action(
        session,
        request,
        user,
        f"dns_service_{action}",
        result.stdout or result.stderr,
        success=result.ok,
    )
    done = {
        "restart": _("Unbound restarted."),
        "enable": _("Unbound enabled at boot."),
        "disable": _("Unbound disabled at boot."),
    }[action]
    set_flash(
        request,
        done
        if result.ok
        else _("{action} failed: {error}", action=action, error=result.stderr),
        kind="success" if result.ok else "error",
    )
    return RedirectResponse("/service", status_code=303)


@router.get("/raw")
async def raw_page(
    request: Request,
    user: User = Depends(require_login),
    settings: Settings = Depends(get_settings),
):
    return render(
        request,
        "raw_config.html",
        user=user,
        text=_live_text(settings),
        raw_base="/dns/raw",
        raw_kind="dns",
    )


@router.post("/raw/validate")
async def raw_validate(
    request: Request,
    text: str = Form(...),
    user: User = Depends(require_role("operator")),
    settings: Settings = Depends(get_settings),
):
    result = await validate_text(settings, text, dns_target(settings))
    return render(
        request,
        "raw_config/_validate_result.html",
        user=user,
        ok=result.ok,
        output=(result.stderr or result.stdout).strip(),
    )


@router.post("/raw/diff")
async def raw_diff(
    request: Request,
    text: str = Form(...),
    user: User = Depends(require_role("operator")),
    settings: Settings = Depends(get_settings),
):
    return render(
        request,
        "raw_config/_diff_result.html",
        user=user,
        lines=unified_diff_lines(_live_text(settings), text, "zz-sandia.conf"),
    )


@router.post("/raw/apply")
async def raw_apply(
    request: Request,
    text: str = Form(...),
    user: User = Depends(require_role("operator")),
    settings: Settings = Depends(get_settings),
):
    return propose_change(
        request,
        settings,
        user,
        text,
        "dns_raw_config_apply",
        "applied raw DNS config edit",
        _("Configuration applied. {service} restarted.", service="Unbound"),
        "/dns/raw",
        target="dns",
    )


@router.get("/integrations")
async def lease_sync_page(
    request: Request,
    user: User = Depends(require_role("admin")),
    settings: Settings = Depends(get_settings),
):
    config = leasesync.load(settings)
    return render(
        request,
        "dns/lease_sync.html",
        user=user,
        config=config,
        schedules=list(leasesync.SCHEDULES),
        public_key=leasesync.public_key(settings),
        commands=leasesync.install_commands(settings, config),
        hint=_(leasesync.hint(config.last_error)) if leasesync.hint(config.last_error) else "",
        last_ok=_when(config.last_ok),
        last_try=_when(config.last_try),
    )


@router.post("/integrations")
async def lease_sync_save(
    request: Request,
    host: str = Form(""),
    port: int = Form(22),
    ssh_user: str = Form(""),
    path: str = Form(leasesync.DEFAULT_PATH),
    schedule: str = Form("off"),
    user: User = Depends(require_role("admin")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    host, ssh_user, path = host.strip(), ssh_user.strip(), path.strip()
    try:
        leasesync.validate(host, port, ssh_user, path, schedule)
    except ValueError as exc:
        set_flash(request, _(str(exc)), kind="error")
        return RedirectResponse("/dns/integrations", status_code=303)
    config = leasesync.load(settings)
    if (host, port) != (config.host, config.port):
        leasesync._file(settings, "known_hosts").unlink(missing_ok=True)  # a new machine: trust it afresh
    config.host, config.port, config.user, config.path, config.schedule = host, port, ssh_user, path, schedule
    leasesync.save(settings, config)
    log_action(session, request, user, "dns_lease_sync_save", f"{ssh_user}@{host}:{port} {path} {schedule}")
    set_flash(request, _("Lease sync settings saved."))
    return RedirectResponse("/dns/integrations", status_code=303)


@router.post("/integrations/key")
async def lease_sync_key(
    request: Request,
    user: User = Depends(require_role("admin")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    leasesync.generate_key(settings)
    log_action(session, request, user, "dns_lease_sync_key", "new Ed25519 key")
    set_flash(request, _("A new key was generated. Add its public line to authorized_keys on the Kea machine."))
    return RedirectResponse("/dns/integrations", status_code=303)


@router.post("/integrations/fetch")
async def lease_sync_fetch(
    request: Request,
    user: User = Depends(require_role("admin")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    try:
        count = await leasesync.fetch(settings)
    except leasesync.SyncError as exc:
        log_action(session, request, user, "dns_lease_sync_failed", str(exc), success=False)
        set_flash(request, _("Fetching the lease file failed: {error}", error=str(exc)), kind="error")
    else:
        log_action(session, request, user, "dns_lease_sync", f"{count} leases")
        set_flash(request, _("Fetched {n} leases.", n=count))
    return RedirectResponse("/dns/integrations", status_code=303)
