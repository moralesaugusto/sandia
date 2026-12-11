"""DNS wall of shame: the clients and names that stand out in the query log.
Plain counts over the parsed log, like the DHCP wall of shame: nothing is
scored or inferred. The log only holds what the journal still has."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass

from .querylog import DnsQuery

TOP_N = 10
WINDOWS = {"24h": 86400, "7d": 7 * 86400, "all": None}  # same keys as the DHCP wall


@dataclass
class ClientRow:
    client: str
    queries: int  # all of the client's queries
    count: int  # the ranked number: blocked, all, or failed queries
    share: float  # count as a share of the client's own queries, or of all queries for the chattiest
    nxdomain: int = 0
    servfail: int = 0
    refused: int = 0


@dataclass
class RepeatRow:
    client: str
    name: str
    count: int
    blocked: bool


def in_window(queries: list[DnsQuery], window: str, now: float) -> list[DnsQuery]:
    seconds = WINDOWS.get(window)
    return queries if seconds is None else [q for q in queries if q.epoch >= now - seconds]


def _per_client(queries: list[DnsQuery]) -> dict[str, list[DnsQuery]]:
    grouped: dict[str, list[DnsQuery]] = {}
    for query in queries:
        grouped.setdefault(query.client, []).append(query)
    return grouped


def top_blocked_clients(queries: list[DnsQuery]) -> list[ClientRow]:
    rows = [
        ClientRow(client, len(mine), blocked, blocked / len(mine))
        for client, mine in _per_client(queries).items()
        if (blocked := sum(1 for q in mine if q.blocked_by))
    ]
    return sorted(rows, key=lambda r: (-r.count, -r.share))[:TOP_N]


def top_chatty_clients(queries: list[DnsQuery]) -> list[ClientRow]:
    total = len(queries)
    rows = [ClientRow(client, len(mine), len(mine), len(mine) / total) for client, mine in _per_client(queries).items()]
    return sorted(rows, key=lambda r: -r.count)[:TOP_N]


def top_repeaters(queries: list[DnsQuery]) -> list[RepeatRow]:
    """The same client asking for the same name again and again. Two asks are
    not a pattern, so a pair needs at least 3."""
    counts = Counter((q.client, q.name) for q in queries)
    blocked = {(q.client, q.name) for q in queries if q.blocked_by}
    ranked = [(pair, n) for pair, n in counts.most_common(TOP_N) if n >= 3]
    return [RepeatRow(client, name, n, (client, name) in blocked) for (client, name), n in ranked]


def top_failure_clients(queries: list[DnsQuery]) -> list[ClientRow]:
    """Clients with the most answers that are not an answer: NXDOMAIN (a name
    that does not exist, not one that was blocked), SERVFAIL and REFUSED."""
    rows = []
    for client, mine in _per_client(queries).items():
        real = [q for q in mine if not q.blocked_by]
        nx = sum(1 for q in real if q.rcode == "NXDOMAIN")
        fail = sum(1 for q in real if q.rcode == "SERVFAIL")
        refused = sum(1 for q in real if q.rcode == "REFUSED")
        if nx + fail + refused:
            rows.append(ClientRow(client, len(mine), nx + fail + refused, (nx + fail + refused) / len(mine), nx, fail, refused))
    return sorted(rows, key=lambda r: (-r.count, -r.share))[:TOP_N]
