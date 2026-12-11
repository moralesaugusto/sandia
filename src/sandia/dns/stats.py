"""Unbound statistics: the live counters from `unbound-control
stats_noreset`, and a history of them sampled into SQLite (Unbound itself
keeps only running totals)."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from itertools import pairwise

from sqlmodel import Session, col, select

from .. import advanced
from ..models import DnsStatSample
from . import retention, speed
from .ctrl import UnboundControlError, run_control
from .querylog import DnsQuery

SAMPLE_INTERVAL = 60
RCODES = ("NOERROR", "NXDOMAIN", "SERVFAIL", "REFUSED", "FORMERR")


def parse_stats(text: str) -> dict[str, float]:
    stats = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            try:
                stats[key] = float(value)
            except ValueError:
                continue
    return stats


@dataclass
class StatsSummary:
    queries: int
    cache_hits: int
    cache_misses: int
    hit_ratio: float | None  # None until there has been a query
    uptime: int
    recursion_ms: float | None
    rcodes: dict[str, int]
    qtypes: dict[str, int]
    secure: int
    bogus: int
    memory_bytes: int
    tls_queries: int
    https_queries: int
    extended: bool  # whether per-type and per-rcode counters are on


def summarize(stats: dict[str, float]) -> StatsSummary:
    queries = int(stats.get("total.num.queries", 0))
    hits, misses = (
        int(stats.get("total.num.cachehits", 0)),
        int(stats.get("total.num.cachemiss", 0)),
    )
    recursion = stats.get("total.recursion.time.avg")
    return StatsSummary(
        queries=queries,
        cache_hits=hits,
        cache_misses=misses,
        hit_ratio=hits / (hits + misses) if hits + misses else None,
        uptime=int(stats.get("time.up", 0)),
        recursion_ms=recursion * 1000 if recursion else None,
        rcodes={
            name: int(stats[f"num.answer.rcode.{name}"])
            for name in RCODES
            if stats.get(f"num.answer.rcode.{name}")
        },
        qtypes=dict(
            sorted(
                (
                    (key.removeprefix("num.query.type."), int(value))
                    for key, value in stats.items()
                    if key.startswith("num.query.type.") and value
                ),
                key=lambda item: -item[1],
            )
        ),
        secure=int(stats.get("num.answer.secure", 0)),
        bogus=int(stats.get("num.answer.bogus", 0)),
        memory_bytes=int(
            sum(value for key, value in stats.items() if key.startswith("mem."))
        ),
        tls_queries=int(stats.get("num.query.tls", 0)),
        https_queries=int(stats.get("num.query.https", 0)),
        extended="num.query.class.IN" in stats,
    )


async def read_stats(settings) -> dict[str, float]:
    return parse_stats(await run_control(settings, "stats_noreset"))


def record_sample(
    session: Session, stats: dict[str, float], now: float | None = None, keep_days: int = 30
) -> None:
    now = now or time.time()
    session.add(
        DnsStatSample(
            ts=int(now),
            up=int(stats.get("time.up", 0)),
            queries=int(stats.get("total.num.queries", 0)),
            cachehits=int(stats.get("total.num.cachehits", 0)),
            cachemiss=int(stats.get("total.num.cachemiss", 0)),
            noerror=int(stats.get("num.answer.rcode.NOERROR", 0)),
            nxdomain=int(stats.get("num.answer.rcode.NXDOMAIN", 0)),
            servfail=int(stats.get("num.answer.rcode.SERVFAIL", 0)),
            refused=int(stats.get("num.answer.rcode.REFUSED", 0)),
            blocked=int(sum(v for k, v in stats.items() if k.startswith("num.rpz.action."))),
        )
    )
    for old in session.exec(
        select(DnsStatSample).where(DnsStatSample.ts < int(now) - keep_days * 86400)
    ):
        session.delete(old)
    session.commit()


FIELDS = (
    "queries",
    "cachehits",
    "cachemiss",
    "noerror",
    "nxdomain",
    "servfail",
    "refused",
    "blocked",
)

# The coloured parts of a bar, bottom to top; they add up to the queries.
SEGMENTS = ("allowed", "cached", "nxdomain", "blocked", "failed")


def _segments(bucket: dict) -> dict:
    """Split a bucket of counter deltas into SEGMENTS. Unbound counts blocklist
    answers as NXDOMAIN too, so they are taken out of that part, and
    what no counter explains is an answer resolved normally."""
    queries = bucket["queries"]
    blocked = min(bucket["blocked"], queries)
    failed = min(bucket["servfail"] + bucket["refused"], queries - blocked)
    nxdomain = min(max(0, bucket["nxdomain"] - blocked), queries - blocked - failed)
    cached = min(bucket["cachehits"], queries - blocked - failed - nxdomain)
    bucket.update(blocked=blocked, failed=failed, nxdomain=nxdomain, cached=cached)
    bucket["allowed"] = queries - blocked - failed - nxdomain - cached
    return bucket


def log_history(queries: list[DnsQuery], since: float, buckets: int = 60) -> list[dict]:
    """The same bars from the query log, exact for every part including
    custom rules; used for the last hour, where the log is complete."""
    width = max(60.0, (time.time() - since) / buckets)
    out = [{"start": since + i * width, "queries": 0, **dict.fromkeys(SEGMENTS, 0)} for i in range(buckets)]
    for query in queries:
        if query.epoch < since:
            continue
        bucket = out[min(buckets - 1, int((query.epoch - since) // width))]
        if query.blocked_by:
            part = "blocked"
        elif query.rcode in ("SERVFAIL", "REFUSED"):
            part = "failed"
        elif query.rcode == "NXDOMAIN":
            part = "nxdomain"
        else:
            part = "cached" if query.cached else "allowed"
        bucket[part] += 1
        bucket["queries"] += 1
    return out


def history(session: Session, since: float, buckets: int = 48) -> list[dict]:
    """Per-bucket counts of queries and answers since `since`, from the
    difference between consecutive samples. A sample whose uptime went down
    means Unbound restarted, so its own counters are the whole delta."""
    samples = list(
        session.exec(
            select(DnsStatSample)
            .where(DnsStatSample.ts >= int(since) - 3600)
            .order_by(col(DnsStatSample.ts))
        )
    )
    now = time.time()
    width = max(60.0, (now - since) / buckets)
    out = [
        {"start": since + i * width, **dict.fromkeys(FIELDS, 0)} for i in range(buckets)
    ]
    for previous, current in pairwise(samples):
        if current.ts < since:
            continue
        index = min(buckets - 1, int((current.ts - since) // width))
        restarted = current.up < previous.up
        for name in FIELDS:
            now_value, before = getattr(current, name), getattr(previous, name)
            out[index][name] += (
                now_value if restarted or now_value < before else now_value - before
            )
    return [_segments(bucket) for bucket in out]


async def sample_forever(settings, engine) -> None:
    """Background task: one sample every few seconds (an Advanced option, a minute by default)."""
    while True:
        try:
            stats = await read_stats(settings)
            with Session(engine) as session:
                keep = retention.get(settings)
                record_sample(session, stats, keep_days=keep)
                speed.record_speeds(session, await speed.read_speeds(settings), int(time.time()), keep)
        except UnboundControlError:
            pass  # Unbound is down or not installed; the Overview page says so
        await asyncio.sleep(advanced.get(settings).sample_seconds)
