"""Who held an address, and when: the lease records the DHCP server still
keeps for one IP, plus the DHCP log events that name it. Both sources are
limited (the lease file is compacted, the log rotates), so the result says
how far back each one reaches instead of implying a complete history."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from .diagnostics.dhcp_log import DhcpEvent
from .leases import Lease, parse_lease_timestamp
from .wall_of_shame import parse_syslog_timestamp


@dataclass
class Holding:
    mac: str | None
    hostname: str | None
    start: datetime | None  # server local time
    end: datetime | None
    state: str | None


@dataclass
class LoggedEvent:
    time: datetime | None  # server local time
    kind: str
    mac: str | None


@dataclass
class IpHistory:
    ip: str
    holdings: list[Holding]  # newest first
    events: list[LoggedEvent]  # newest first
    oldest_record: datetime | None
    oldest_event: datetime | None
    at: datetime | None = None
    at_holdings: list[Holding] | None = None  # records covering `at`
    at_event: LoggedEvent | None = None  # last lease grant to this IP at or before `at`


def _local(value: str | None) -> datetime | None:
    # Lease files store UTC (dhcpd writes it, Kea's rows are converted to the
    # same shape); the log and the form use the server's local time.
    moment = parse_lease_timestamp(value)
    return moment.replace(tzinfo=UTC).astimezone().replace(tzinfo=None) if moment else None


def build_ip_history(ip: str, records: list[Lease], events: list[DhcpEvent], now: datetime, at: datetime | None = None) -> IpHistory:
    holdings = [
        Holding(record.mac, record.hostname, _local(record.starts), _local(record.ends), record.binding_state)
        for record in records
        if record.ip == ip
    ]
    holdings.sort(key=lambda h: h.start or datetime.min, reverse=True)
    logged = [LoggedEvent(parse_syslog_timestamp(event.timestamp, now), event.kind, event.mac) for event in events if event.ip == ip]
    logged.sort(key=lambda e: e.time or datetime.min, reverse=True)
    history = IpHistory(
        ip=ip,
        holdings=holdings,
        events=logged,
        oldest_record=min((h.start for h in holdings if h.start), default=None),
        oldest_event=min((e.time for e in logged if e.time), default=None),
    )
    if at is not None:
        history.at = at
        history.at_holdings = [h for h in holdings if h.start and h.end and h.start <= at <= h.end]
        history.at_event = next((e for e in logged if e.kind == "DHCPACK" and e.time and e.time <= at), None)
    return history
