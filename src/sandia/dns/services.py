"""Blocked services, AdGuard Home style: switch off whole web services
(TikTok, Steam, Netflix...) or whole categories of them.

The catalogue is AdGuard's public services list (HostlistsRegistry, GPL-3.0),
downloaded on request and kept in Sandia's data directory; Sandia does not
ship a copy. Each service is a set of AdGuard rules. Unbound can only block
whole names, so a rule is used when it is a plain domain (`||name^`,
`||name`, `|name^`) and counted as skipped otherwise (wildcards, regular
expressions, $dnstype, $denyallow): a service can be less complete here
than in AdGuard Home, and the page says so."""

from __future__ import annotations

import base64
import json
import os
import re
import time
from dataclasses import dataclass, field

import httpx

from ..config import Settings
from ..i18n import N_
from .rules import RuleError, domain_name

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
