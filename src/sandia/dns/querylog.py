"""Unbound's query log, from the journal (or a log file). With
`log-queries`, `log-replies` and `log-local-actions` Unbound writes, per
query:

    query: 192.168.1.20 example.com. A IN
    info: ads.example. always_nxdomain 192.168.1.20@40470 ads.example. A IN
    reply: 192.168.1.20 example.com. A IN NOERROR 0.309934 0 103

(the info line only when a local-zone action applied). A query counts as
blocked only when such an action line says so - an NXDOMAIN from the
upstream is never reported as a block. Lines look like journalctl's "short"
output ("Dec 11 04:04:39 host unbound[867]: [867:0] reply: ...") or a log
file with Unbound's own `[1796961880] unbound[867:0] reply: ...` prefix.
"""

from __future__ import annotations

import re
import threading
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime

from .. import advanced
from ..config import JOURNAL, Settings
from ..diagnostics.dhcp_log import read_journal, tail
from . import retention

# Local-zone actions that answer without asking an upstream; "transparent"
# and "static" match without blocking anything.
BLOCKING_ACTIONS = {
    "always_nxdomain",
    "always_refuse",
    "always_null",
    "deny",
    "refuse",
    "redirect",
    "always_transparent_deny",
}

DNS_JOURNAL_LINES = 60_000

_SHORT_RE = re.compile(
    r"^(?P<ts>\w{3}\s+\d+\s+\d{2}:\d{2}:\d{2})\s+\S+\s+unbound(?:\[\d+\])?:\s+(?:\[\d+:\d+\]\s+)?(?P<msg>.*)$"
)
_FILE_RE = re.compile(r"^\[(?P<epoch>\d+)\]\s+unbound\[\d+:\d+\]\s+(?P<msg>.*)$")
_REPLY_RE = re.compile(
    r"^reply: (?P<client>\S+) (?P<name>\S+) (?P<type>\S+) IN (?P<rcode>\S+) (?P<secs>[\d.]+) (?P<cached>[01]) (?P<size>\d+)"
)
_ACTION_RE = re.compile(
    r"^info: (?P<zone>\S+) (?P<action>\S+) (?P<client>[^\s@]+)@\d+ (?P<name>\S+) (?P<type>\S+) IN$"
)
_RPZ_RE = re.compile(
    r"^info: rpz: applied \[(?P<list>[^\]]*)\] (?P<trigger>\S+) (?P<action>\S+) (?P<client>[^\s@]+)@\d+ (?P<name>\S+) (?P<type>\S+) IN"
)


@dataclass
class DnsQuery:
    timestamp: str  # syslog style, "Dec 11 04:04:39"
    client: str
    name: str  # lower case, no trailing dot
    qtype: str
    rcode: str
    cached: bool
    seconds: float
    blocked_by: str | None  # the local zone or blocklist that answered, else None
    action: str | None
    epoch: int = 0  # seconds since 1970; the journal gives no year, so this is the latest such date


def _name(raw: str) -> str:
    return raw.lower().rstrip(".") or "."


def _short_epoch(timestamp: str, now: float) -> int:
    """Epoch of a syslog timestamp ("Dec 11 04:04:39"), taking the most recent
    year that does not put it in the future."""
    current = datetime.fromtimestamp(now)
    try:
        moment = datetime.strptime(f"{current.year} {timestamp}", "%Y %b %d %H:%M:%S")
        if moment > current:
            moment = moment.replace(year=current.year - 1)
    except ValueError:
        return 0
    return int(moment.timestamp())


def parse_query_log(text: str) -> list[DnsQuery]:
    now = time.time()
    queries: list[DnsQuery] = []
    pending: dict[tuple[str, str, str], tuple[str, str]] = {}
    for line in text.splitlines():
        match = _SHORT_RE.match(line)
        if match:
            timestamp = match.group("ts")
            epoch = _short_epoch(timestamp, now)
        elif match := _FILE_RE.match(line):
            epoch = int(match.group("epoch"))
            moment = datetime.fromtimestamp(epoch)
            timestamp = f"{moment:%b} {moment.day:2d} {moment:%H:%M:%S}"
        else:
            continue
        msg = match.group("msg")
        if msg.startswith("reply: "):
            reply = _REPLY_RE.match(msg)
            if not reply:
                continue
            name = _name(reply["name"])
            blocked = pending.pop((reply["client"], name, reply["type"]), None)
            queries.append(
                DnsQuery(
                    timestamp=timestamp,
                    client=reply["client"],
                    name=name,
                    qtype=reply["type"],
                    rcode=reply["rcode"],
                    cached=reply["cached"] == "1",
                    seconds=float(reply["secs"]),
                    blocked_by=blocked[0] if blocked else None,
                    action=blocked[1] if blocked else None,
                    epoch=epoch,
                )
            )
        elif msg.startswith("info: rpz:"):
            rpz = _RPZ_RE.match(msg)
            if rpz and rpz["action"] != "rpz-passthru":
                pending[(rpz["client"], _name(rpz["name"]), rpz["type"])] = (
                    f"rpz:{rpz['list']}",
                    rpz["action"],
                )
        elif msg.startswith("info: "):
            action = _ACTION_RE.match(msg)
            if action and action["action"] in BLOCKING_ACTIONS:
                pending[(action["client"], _name(action["name"]), action["type"])] = (
                    _name(action["zone"]),
                    action["action"],
                )
    return queries


def cleared_file(settings: Settings):
    return settings.data_dir / "dns-log-cleared"


def clear_log(settings: Settings) -> None:
    """Hides everything logged so far. Unbound's journal itself is not
    deleted (it is shared with other services); Sandia just stops reading
    entries up to now."""
    cleared_file(settings).write_text(str(int(time.time()) + 1))


# Reading and parsing the journal takes ~1.5 s with ~25,000 queries in it, and
# the dashboard, DNS overview, query log and Wall of Shame all need it. One read
# is shared for this long; callers must not modify the returned queries.
REUSE_SECONDS = 15
_reuse_lock = threading.Lock()
_reused: tuple[tuple, float, list[DnsQuery], str | None] | None = None


def load_dns_queries(
    settings: Settings, since: float | None = None, until: float | None = None
) -> tuple[list[DnsQuery], str | None]:
    """(queries oldest first, reason the log is unavailable or None). since and
    until (epoch seconds) narrow it. Slow: request handlers run it with
    asyncio.to_thread so other requests are not held up."""
    if until is None:
        # The newest lines filtered by since are the same lines journalctl
        # returns for --since, so the shared read serves every open window.
        queries, unavailable = _reused_queries(settings)
    else:
        queries, unavailable = _read_queries(settings, since, until)
    oldest = time.time() - retention.get(settings) * 86400
    if since is not None:
        oldest = max(oldest, since)
    try:
        oldest = max(oldest, int(cleared_file(settings).read_text()))
    except (OSError, ValueError):
        pass
    return [q for q in queries if q.epoch >= oldest and (until is None or q.epoch <= until)], unavailable


def _reused_queries(settings: Settings) -> tuple[list[DnsQuery], str | None]:
    global _reused
    path = settings.dns_log_path
    window = advanced.get(settings)
    key: tuple = (str(path), settings.unbound_service_name, window.dns_log_lines)
    if path != JOURNAL or settings.dummy_data:
        try:
            stat = path.stat()
            key += (stat.st_mtime_ns, stat.st_size)  # a log file is re-read as soon as it changes
        except OSError:
            pass
    with _reuse_lock:  # concurrent requests wait for one read instead of each reading
        if _reused and _reused[0] == key and time.monotonic() - _reused[1] < REUSE_SECONDS:
            return _reused[2], _reused[3]
        queries, unavailable = _read_queries(settings, None, None)
        _reused = (key, time.monotonic(), queries, unavailable)
        return queries, unavailable


def _read_queries(settings: Settings, since: float | None, until: float | None) -> tuple[list[DnsQuery], str | None]:
    path = settings.dns_log_path
    if path == JOURNAL and not settings.dummy_data:
        window = advanced.get(settings)
        text, unavailable = read_journal(
            settings,
            settings.unbound_service_name,
            window.dns_log_lines,
            window.dns_log_bytes,
            since,
            until,
        )
        return ([], unavailable) if unavailable else (parse_query_log(text), None)
    if not path.exists():
        return [], f"DNS log not found at {path}"
    try:
        text = tail(path, advanced.get(settings).dns_log_bytes)
    except OSError as exc:
        return [], f"DNS log not readable: {exc}"
    return parse_query_log(text), None


def facets(queries: list[DnsQuery], macs: dict[str, str], vendor_of, limit: int = 200) -> dict:
    """What is in the log, for the filter lists: clients and vendors with their
    query counts, most active first."""
    clients = Counter(q.client for q in queries)
    vendors = Counter((vendor_of(macs[ip]) if ip in macs else None) or UNKNOWN_VENDOR for ip in clients.elements())
    return {"clients": clients.most_common(limit), "vendors": vendors.most_common(limit)}


def top(queries: list[DnsQuery], key, limit: int = 10) -> list[tuple[str, int]]:
    return Counter(key(q) for q in queries).most_common(limit)


STATUSES = ("blocked", "allowed", "noerror", "nxdomain", "servfail", "refused", "cached")
UNKNOWN_VENDOR = "-"


def filter_queries(
    queries: list[DnsQuery],
    text: str = "",
    qtype: str = "",
    status: str = "",
    macs: dict[str, str] | None = None,
    vendor_of=None,
    client: str = "",
    vendor: str = "",
) -> list[DnsQuery]:
    """Newest first. `text` matches the name, the client address, the client's
    MAC address or its vendor (`macs` maps client address to MAC, `vendor_of`
    a MAC to its vendor). `client` and `vendor` are exact picks from the lists
    the page offers; vendor UNKNOWN_VENDOR picks clients with none."""
    text = text.strip().lower()
    macs = macs or {}
    vendors = {ip: (vendor_of(mac) if vendor_of and mac else None) or "" for ip, mac in macs.items()}
    out = []
    for query in reversed(queries):
        who = vendors.get(query.client, "")
        if text and not any(text in field for field in (query.name, query.client, macs.get(query.client, ""), who.lower())):
            continue
        if client and query.client != client:
            continue
        if vendor and (who or UNKNOWN_VENDOR) != vendor:
            continue
        if qtype and query.qtype != qtype:
            continue
        if status == "blocked" and not query.blocked_by:
            continue
        if status == "allowed" and query.blocked_by:
            continue
        if status == "noerror" and query.rcode != "NOERROR":
            continue
        if status == "refused" and query.rcode != "REFUSED":
            continue
        if status == "nxdomain" and query.rcode != "NXDOMAIN":
            continue
        if status == "servfail" and query.rcode != "SERVFAIL":
            continue
        if status == "cached" and not query.cached:
            continue
        out.append(query)
    return out
