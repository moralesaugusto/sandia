"""Blocklists Sandia downloads and converts (AdGuard filter or hosts format).

Each list is fetched over http(s), converted to an RPZ zone file
(adguard.build_zone) and written where Unbound loads it from. The zone is
referenced from zz-sandia.conf (a change that goes through review); the
list's own details - title, source URL, rule count, when it last changed -
and the update schedule are kept in a small JSON file in Sandia's data
directory, because they are not Unbound settings."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

import httpx

from ..config import Settings
from ..dhcpd.parser import ParseError
from .adguard import build_zone, parse_list
from .ctrl import UnboundControlError, run_control
from .model import DEFAULT_LISTS, LIST_FILE_PREFIX, ZONE_SUFFIX, Blocklist

log = logging.getLogger(__name__)
MAX_BYTES = 64 * 1024 * 1024
FETCH_TIMEOUT = 60.0
CHECK_EVERY = 300  # seconds between looks at which lists are due
SCHEDULES = {"off": 0, "6h": 6 * 3600, "12h": 12 * 3600, "daily": 86400, "weekly": 7 * 86400}


class ListError(Exception):
    pass


@dataclass
class ListInfo:
    title: str
    url: str
    rules: int = 0
    exceptions: int = 0
    skipped: int = 0
    sha: str = ""
    etag: str = ""
    updated: int = 0  # when the content last changed
    checked: int = 0  # when the source was last asked
    message: str = ""  # outcome of the last check, "" when it went fine


@dataclass
class ListState:
    schedule: str = "off"
    lists: dict[str, ListInfo] = field(default_factory=dict)
    dismissed: list[str] = field(default_factory=list)  # default lists the user removed


def _state_path(settings: Settings) -> Path:
    return settings.data_dir / "dns-lists.json"


def load_state(settings: Settings) -> ListState:
    """The saved state, plus the default lists the user has not removed."""
    try:
        raw = json.loads(_state_path(settings).read_text())
        schedule = raw.get("schedule", "off")
        state = ListState(
            schedule if schedule in SCHEDULES else "off",
            {slug: ListInfo(**info) for slug, info in raw.get("lists", {}).items()},
            [str(slug) for slug in raw.get("dismissed", [])],
        )
    except (OSError, ValueError, TypeError):
        state = ListState()
    for slug, (title, url) in DEFAULT_LISTS.items():
        if slug not in state.dismissed:
            state.lists.setdefault(slug, ListInfo(title, url))
    return state


def blocked_names(settings: Settings, config) -> int:
    """Rules in the blocklists that are switched on, as Sandia counted them
    when it last downloaded each list."""
    state = load_state(settings)
    slugs = [b.name.removesuffix(ZONE_SUFFIX) for b in config.blocklists if b.enabled and b.managed]
    return sum(state.lists[slug].rules for slug in slugs if slug in state.lists)


def offer_defaults(settings: Settings, config) -> None:
    """Adds the default lists, switched off, to a configuration that lacks them
    (an install from before they existed) unless the user removed them."""
    dismissed = load_state(settings).dismissed
    present = {b.name for b in config.blocklists}
    for slug in DEFAULT_LISTS:
        if slug not in dismissed and slug + ZONE_SUFFIX not in present:
            config.blocklists.append(Blocklist(slug + ZONE_SUFFIX, "", managed=True, enabled=False))


def dismiss_default(settings: Settings, slug: str) -> None:
    if slug in DEFAULT_LISTS:
        state = load_state(settings)
        state.dismissed = sorted({*state.dismissed, slug})
        save_state(settings, state)


def save_state(settings: Settings, state: ListState) -> None:
    path = _state_path(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps({"schedule": state.schedule, "lists": {k: asdict(v) for k, v in state.lists.items()}, "dismissed": state.dismissed}, indent=1))
    temp.replace(path)


def slugify(title: str, taken: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:32].strip("-") or "list"
    slug, n = base, 2
    while slug in taken:
        slug, n = f"{base}-{n}", n + 1
    return slug


def zone_path(settings: Settings, slug: str) -> Path:
    return settings.unbound_rpz_dir / f"{LIST_FILE_PREFIX}{slug}.rpz"


def check_url(url: str) -> str:
    url = url.strip()
    if not re.match(r"^https?://[^\s\"']+$", url):
        raise ListError("the address must start with http:// or https://")
    return url


async def _fetch(url: str, etag: str) -> tuple[str, str] | None:
    """(text, etag) of the list, or None when the server says it has not changed."""
    headers = {"If-None-Match": etag} if etag else {}
    try:
        async with (
            httpx.AsyncClient(timeout=FETCH_TIMEOUT, follow_redirects=True) as client,
            client.stream("GET", url, headers=headers) as response,
        ):
            if response.status_code == 304:
                return None
            if response.status_code != 200:
                raise ListError(f"the server answered HTTP {response.status_code}")
            chunks, size = [], 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > MAX_BYTES:
                    raise ListError(f"the list is larger than {MAX_BYTES // 1024 // 1024} MB")
                chunks.append(chunk)
            return b"".join(chunks).decode("utf-8", errors="replace"), response.headers.get("etag", "")
    except httpx.HTTPError as exc:
        raise ListError(f"cannot download the list: {exc}") from exc


def _write_zone(settings: Settings, slug: str, text: str) -> None:
    path = zone_path(settings, slug)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(text)
    temp.chmod(0o644)
    os.replace(temp, path)


@dataclass
class Outcome:
    status: str  # "updated", "unchanged" or "error"
    message: str


async def refresh(settings: Settings, slug: str, reload: bool = True, force: bool = False) -> Outcome:
    """Downloads the list and, if its content changed, rewrites the zone file
    and tells Unbound to reload that zone. The result is also kept in the
    list's state, so a scheduled run leaves a trace on the page."""
    state = load_state(settings)
    info = state.lists.get(slug)
    if info is None:
        raise ListError(f"unknown list {slug!r}")
    info.checked = int(time.time())
    zone_exists = zone_path(settings, slug).exists()
    try:
        fetched = await _fetch(info.url, "" if force or not zone_exists else info.etag)
        if fetched is None:
            info.message = ""
            return Outcome("unchanged", "already up to date")
        text, etag = fetched
        sha = hashlib.sha256(text.encode()).hexdigest()
        if sha == info.sha and zone_exists and not force:
            info.etag, info.message = etag, ""
            return Outcome("unchanged", "already up to date")
        parsed = parse_list(text)
        if not (parsed.block_subtree or parsed.block_exact):
            raise ListError("no usable rules found: is this an AdGuard or hosts format list?")
        zone = build_zone(slug + ZONE_SUFFIX, parsed, int(time.time()))
        _write_zone(settings, slug, zone.text)
        info.sha, info.etag, info.updated, info.message = sha, etag, info.checked, ""
        info.rules, info.exceptions, info.skipped = zone.rules, zone.exceptions, zone.skipped
        note = f"updated: {zone.rules} rules"
        if reload:
            try:
                await run_control(settings, "auth_zone_reload", slug + ZONE_SUFFIX)
            except UnboundControlError as exc:
                note += f" (written, but Unbound did not reload it: {exc})"
                info.message = note
        return Outcome("updated", note)
    except ListError as exc:
        info.message = str(exc)
        return Outcome("error", str(exc))
    finally:
        save_state(settings, state)


def remove_unused(settings: Settings, live_slugs: set[str]) -> None:
    """Forgets lists no longer in the config, with their zone files."""
    state = load_state(settings)
    for slug in [s for s in state.lists if s not in live_slugs]:
        del state.lists[slug]
    save_state(settings, state)
    folder = settings.unbound_rpz_dir
    if folder.is_dir():
        for path in folder.glob(f"{LIST_FILE_PREFIX}*.rpz"):
            if path.name.removeprefix(LIST_FILE_PREFIX).removesuffix(".rpz") not in live_slugs:
                with contextlib.suppress(OSError):
                    path.unlink()


def due(state: ListState, live_slugs: set[str], now: float) -> list[str]:
    every = SCHEDULES[state.schedule]
    if not every:
        return []
    return [s for s in live_slugs if s in state.lists and now - state.lists[s].checked >= every]


async def refresh_forever(settings: Settings) -> None:
    """Background task: refresh each list when its schedule says it is due."""
    from .config_file import (
        parse_dns_config,  # local import: config_file does not need this module
    )

    while True:
        try:
            text = settings.unbound_conf_path.read_text() if settings.unbound_conf_path.exists() else ""
            managed = [b for b in parse_dns_config(text).blocklists if b.managed]
            enabled = {b.slug for b in managed if b.enabled}
            for slug in due(load_state(settings), enabled, time.time()):
                await refresh(settings, slug)
            remove_unused(settings, {b.slug for b in managed})  # a disabled list is kept
        except (ParseError, OSError, ListError) as exc:
            log.warning("scheduled blocklist update skipped: %s", exc)
        await asyncio.sleep(CHECK_EVERY)
