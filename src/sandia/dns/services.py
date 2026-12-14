"""Blocked services, AdGuard Home style: switch off whole web services
(TikTok, Steam, Netflix...) or whole categories of them - or detect them:
answer as usual and mark their queries in the query log.

The catalogue is AdGuard's public services list (HostlistsRegistry, GPL-3.0),
downloaded on request and kept in Sandia's data directory; Sandia does not
ship a copy. Each service is a set of AdGuard rules. Unbound can only block
whole names, so a rule is used when it is a plain domain (`||name^`,
`||name`, `|name^`) and counted as skipped otherwise (wildcards, regular
expressions, $dnstype, $denyallow): a service can be less complete here
than in AdGuard Home, and the page says so."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field

import httpx
from sqlmodel import Session

from ..config import Settings
from ..dhcpd.apply import apply_new_config, config_lock
from ..dhcpd.parser import ParseError
from ..i18n import N_
from ..models import AuditLog
from ..rollback_window import rollback_offer
from .config_file import parse_dns_config, render_dns_config
from .lists import CHECK_EVERY, SCHEDULES
from .rules import RuleError, domain_name
from .target import dns_target

log = logging.getLogger(__name__)

CATALOGUE_URL = "https://adguardteam.github.io/HostlistsRegistry/assets/services.json"
MAX_BYTES = 8 * 1024 * 1024
FETCH_TIMEOUT = 60.0
_ID_RE = re.compile(r"^[a-z0-9_]{1,64}$")
# Modifiers that still mean "block this name": AdGuard's own way of spelling NXDOMAIN.
_PLAIN_MODIFIERS = {"", "important", "dnsrewrite=NXDOMAIN;;"}

# AdGuard's category ids, in the order the page shows them.
GROUPS = {
    "social_network": N_("Social networks"),
    "messenger": N_("Messengers"),
    "streaming": N_("Streaming"),
    "gaming": N_("Gaming"),
    "ai": N_("AI"),
    "shopping": N_("Shopping"),
    "dating": N_("Dating"),
    "gambling": N_("Gambling"),
    "privacy": N_("Privacy"),
    "software": N_("Software"),
    "hosting": N_("Hosting"),
    "cdn": N_("CDN"),
    "other": N_("Other"),
}


class CatalogueError(Exception):
    pass


@dataclass
class Service:
    id: str
    name: str
    group: str
    domains: list[str]
    skipped: int  # rules Unbound cannot enforce
    icon: str = ""  # data: URL of the SVG icon, for an <img> (never inlined)


@dataclass
class Catalogue:
    services: list[Service] = field(default_factory=list)
    fetched: float = 0.0

    def by_id(self) -> dict[str, Service]:
        return {s.id: s for s in self.services}


def rule_domain(rule: str) -> str | None:
    """The domain an AdGuard service rule blocks, or None when it says more
    than "block this name and its subdomains"."""
    body, _sep, modifiers = rule.strip().partition("$")
    if modifiers not in _PLAIN_MODIFIERS:
        return None
    if body.startswith("||"):
        body = body[2:]
    elif body.startswith("|"):
        body = body[1:]
    else:
        return None
    try:
        return domain_name(body.removesuffix("^"))
    except RuleError:
        return None


def parse_catalogue(text: str) -> list[Service]:
    try:
        raw = json.loads(text)["blocked_services"]
    except (ValueError, KeyError, TypeError) as exc:
        raise CatalogueError("not an AdGuard services list") from exc
    if not isinstance(raw, list):
        raise CatalogueError("not an AdGuard services list")
    services = []
    for entry in raw:
        if (
            not isinstance(entry, dict)
            or not _ID_RE.match(str(entry.get("id", "")))
            or not isinstance(entry.get("rules"), list)
        ):
            continue
        domains, skipped = [], 0
        for rule in entry["rules"]:
            domain = rule_domain(str(rule))
            if domain is None:
                skipped += 1
            elif domain not in domains:
                domains.append(domain)
        svg = str(entry.get("icon_svg", ""))
        icon = "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode() if svg.startswith("<svg") else ""
        group = str(entry.get("group", ""))
        services.append(
            Service(entry["id"], str(entry.get("name") or entry["id"])[:80], group if group in GROUPS else "", domains, skipped, icon)
        )
    if not services:
        raise CatalogueError("the list has no services")
    return sorted(services, key=lambda s: s.name.lower())


def _path(settings: Settings):
    return settings.data_dir / "dns-services.json"


def load_catalogue(settings: Settings) -> Catalogue | None:
    """The downloaded catalogue, None before the first download."""
    path = _path(settings)
    try:
        text = path.read_text()
    except FileNotFoundError:
        return None
    return Catalogue(parse_catalogue(text), path.stat().st_mtime)


async def download(settings: Settings) -> Catalogue:
    try:
        async with (
            httpx.AsyncClient(timeout=FETCH_TIMEOUT, follow_redirects=True) as client,
            client.stream("GET", CATALOGUE_URL) as response,
        ):
            if response.status_code != 200:
                raise CatalogueError(f"the server answered HTTP {response.status_code}")
            chunks, size = [], 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > MAX_BYTES:
                    raise CatalogueError(f"the list is larger than {MAX_BYTES // 1024 // 1024} MB")
                chunks.append(chunk)
    except httpx.HTTPError as exc:
        raise CatalogueError(f"cannot download the list: {exc}") from exc
    text = b"".join(chunks).decode("utf-8", errors="replace")
    services = parse_catalogue(text)  # refuse to save something unusable
    path = _path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(text)
    os.replace(temp, path)
    return Catalogue(services, time.time())


def with_current_domains(blocked: dict[str, list[str]], catalogue: Catalogue | None) -> dict[str, list[str]]:
    """The blocked services with the catalogue's current domains; a service
    the catalogue no longer lists keeps what it blocked."""
    known = catalogue.by_id() if catalogue else {}
    return {sid: known[sid].domains if sid in known else domains for sid, domains in blocked.items()}


# Automatic updates: download the list on a schedule, then apply the new
# domains of the blocked services through the usual pipeline.

def _schedule_path(settings: Settings):
    return settings.data_dir / "dns-services-schedule"


def load_schedule(settings: Settings) -> str:
    try:
        schedule = _schedule_path(settings).read_text().strip()
    except FileNotFoundError:
        return "off"
    return schedule if schedule in SCHEDULES else "off"


def save_schedule(settings: Settings, schedule: str) -> None:
    path = _schedule_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(schedule)


_last_try = 0.0  # a failed download waits a whole interval before the next try
_failed_text = ""  # a config Unbound refused is not tried again


def _audit(engine, action: str, detail: str, success: bool) -> None:
    with Session(engine) as session:
        session.add(AuditLog(username="system", action=action, detail=detail[:500], success=success, ip_address="local"))
        session.commit()


async def update_if_due(settings: Settings, engine) -> None:
    global _last_try, _failed_text
    every = SCHEDULES[load_schedule(settings)]
    if not every:
        return
    path, now = _path(settings), time.time()
    if now - max(path.stat().st_mtime if path.exists() else 0, _last_try) >= every:
        _last_try = now
        try:
            catalogue = await download(settings)
        except CatalogueError as exc:
            _audit(engine, "dns_services_catalogue_failed", f"scheduled update: {exc}", False)
            return
        _audit(engine, "dns_services_catalogue", f"scheduled update: {len(catalogue.services)} services", True)
    async with config_lock:
        if rollback_offer(settings, "dns"):
            return  # a change can still be rolled back; applying now would end that offer
        target = dns_target(settings)
        config = parse_dns_config(target.conf_path.read_text() if target.conf_path.exists() else "")
        catalogue = load_catalogue(settings)
        blocked, detected = with_current_domains(config.services, catalogue), with_current_domains(config.detect, catalogue)
        if (blocked, detected) == (config.services, config.detect):
            return
        config.services, config.detect = blocked, detected
        text = render_dns_config(config)
        if text == _failed_text:
            return
        result = await apply_new_config(settings, text, target)
    _failed_text = "" if result.ok else text
    _audit(engine, "dns_blocked_services_update", f"new domains from the service list: {result.output}", result.ok)


async def update_forever(settings: Settings, engine) -> None:
    """Background task: the scheduled service list update."""
    while True:
        try:
            await update_if_due(settings, engine)
        except (OSError, ParseError, ValueError, CatalogueError) as exc:
            log.warning("scheduled service list update skipped: %s", exc)
        await asyncio.sleep(CHECK_EVERY)
