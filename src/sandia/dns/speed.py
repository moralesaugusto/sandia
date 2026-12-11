"""How fast the upstream resolvers answer. Unbound keeps a smoothed
round-trip time for every server it has forwarded to (`unbound-control
dump_infra`); Sandia reads it live and samples it for averages. The answer
time clients see comes from the query log."""

from __future__ import annotations

from dataclasses import dataclass

from sqlmodel import Session, func, select

from ..models import DnsUpstreamSample
from .ctrl import run_control
from .querylog import DnsQuery
from .upstreams import PROVIDERS

TIMEOUT_MS = 120000  # Unbound's cap for a server that is not answering


def parse_infra(text: str) -> dict[str, int]:
    """Server -> round-trip time in ms, for the servers queries are
    forwarded to (zone "."). Lines for other zones are the authoritative
    servers a resolver without forwarders talks to; they are not upstreams."""
    speeds = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 3 or parts[1] != "." or "rtt" not in parts[2:]:
            continue
        try:
            speeds[parts[0]] = int(parts[parts.index("rtt") + 1])
        except (IndexError, ValueError):
            continue
    return speeds


def label(server: str) -> str:
    """The provider's name when the address belongs to one of the presets."""
    address = server.partition("@")[0]
    for name, lines in PROVIDERS.values():
        if any(line.split()[0] == address for line in lines):
            return name
    return ""


async def read_speeds(settings) -> dict[str, int]:
    return parse_infra(await run_control(settings, "dump_infra"))


def record_speeds(session: Session, speeds: dict[str, int], now: int, keep_days: int) -> None:
    for server, rtt in speeds.items():
        if rtt < TIMEOUT_MS:  # a server that is not answering would wreck the average
            session.add(DnsUpstreamSample(ts=now, server=server, rtt_ms=rtt))
    for old in session.exec(select(DnsUpstreamSample).where(DnsUpstreamSample.ts < now - keep_days * 86400)):
        session.delete(old)
    session.commit()


@dataclass
class UpstreamRow:
    server: str
    label: str
    rtt_ms: int | None  # now; None when Unbound has no estimate any more
    average_ms: float | None
    samples: int


def rows(session: Session, speeds: dict[str, int], since: float) -> list[UpstreamRow]:
    averages = {
        server: (avg, n)
        for server, avg, n in session.exec(
            select(DnsUpstreamSample.server, func.avg(DnsUpstreamSample.rtt_ms), func.count())
            .where(DnsUpstreamSample.ts >= int(since))
            .group_by(DnsUpstreamSample.server)
        )
    }
    result = [
        UpstreamRow(server, label(server), speeds.get(server), averages.get(server, (None, 0))[0], averages.get(server, (None, 0))[1])
        for server in speeds.keys() | averages.keys()
    ]
    return sorted(result, key=lambda r: (r.rtt_ms is None, r.rtt_ms if r.rtt_ms is not None else r.average_ms or 0))


@dataclass
class AnswerTimes:
    count: int
    average_ms: float
    p95_ms: float
    cached_ms: float | None
    uncached_ms: float | None


def answer_times(queries: list[DnsQuery], since: float) -> AnswerTimes | None:
    """How long Unbound took to answer the clients, from the query log.
    Blocked answers are left out: they cost nothing and would flatter it."""
    chosen = [q for q in queries if q.epoch >= since and not q.blocked_by]
    if not chosen:
        return None
    times = sorted(q.seconds * 1000 for q in chosen)

    def average(group: list[float]) -> float | None:
        return sum(group) / len(group) if group else None

    return AnswerTimes(
        count=len(chosen),
        average_ms=sum(times) / len(times),
        p95_ms=times[min(len(times) - 1, int(len(times) * 0.95))],
        cached_ms=average([q.seconds * 1000 for q in chosen if q.cached]),
        uncached_ms=average([q.seconds * 1000 for q in chosen if not q.cached]),
    )
