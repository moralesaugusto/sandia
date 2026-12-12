import time
from datetime import datetime

import pytest

from sandia.diagnostics.dhcp_log import DhcpEvent
from sandia.ip_history import build_ip_history
from sandia.leases import Lease

NOW = datetime(2026, 9, 4, 12, 0, 0)


@pytest.fixture(autouse=True)
def utc_server(monkeypatch):
    # Lease files are UTC and the page shows server local time; pin it.
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def lease(ip, mac, starts, ends, state="active", hostname=None):
    return Lease(ip, mac, hostname, starts, ends, state)


def event(timestamp, kind, ip, mac):
    return DhcpEvent(timestamp, kind, ip, mac, None, None, None, "")


RECORDS = [
    lease("192.168.1.60", "aa:aa:aa:aa:aa:01", "3 2026/09/02 08:00:00", "3 2026/09/02 12:00:00", "free", "old-laptop"),
    lease("192.168.1.60", "aa:aa:aa:aa:aa:02", "3 2026/09/02 13:00:00", "4 2026/09/03 01:00:00", "active", "phone"),
    lease("192.168.1.61", "aa:aa:aa:aa:aa:03", "3 2026/09/02 13:00:00", "4 2026/09/03 01:00:00"),
]
EVENTS = [
    event("Sep  2 07:59:58", "DHCPDISCOVER", None, "aa:aa:aa:aa:aa:01"),
    event("Sep  2 08:00:00", "DHCPACK", "192.168.1.60", "aa:aa:aa:aa:aa:01"),
    event("Sep  2 13:00:00", "DHCPACK", "192.168.1.60", "aa:aa:aa:aa:aa:02"),
    event("Sep  2 13:00:00", "DHCPACK", "192.168.1.61", "aa:aa:aa:aa:aa:03"),
]


def test_lists_only_this_address_newest_first():
    history = build_ip_history("192.168.1.60", RECORDS, EVENTS, NOW)
    assert [h.mac for h in history.holdings] == ["aa:aa:aa:aa:aa:02", "aa:aa:aa:aa:aa:01"]
    assert [e.mac for e in history.events] == ["aa:aa:aa:aa:aa:02", "aa:aa:aa:aa:aa:01"]
    assert history.oldest_record == datetime(2026, 9, 2, 8, 0)
    assert history.oldest_event == datetime(2026, 9, 2, 8, 0)


def test_answers_who_held_it_at_a_moment_from_the_records():
    history = build_ip_history("192.168.1.60", RECORDS, EVENTS, NOW, datetime(2026, 9, 2, 10, 30))
    assert [h.mac for h in history.at_holdings] == ["aa:aa:aa:aa:aa:01"]
    assert history.at_event.mac == "aa:aa:aa:aa:aa:01"
    # Between the two leases nobody held it; the log still shows the last grant.
    gap = build_ip_history("192.168.1.60", RECORDS, EVENTS, NOW, datetime(2026, 9, 2, 12, 30))
    assert gap.at_holdings == [] and gap.at_event.mac == "aa:aa:aa:aa:aa:01"
    # Before anything retained: no answer is made up.
    early = build_ip_history("192.168.1.60", RECORDS, EVENTS, NOW, datetime(2026, 9, 1, 9, 0))
    assert early.at_holdings == [] and early.at_event is None


def test_lease_times_are_shown_in_server_local_time(monkeypatch):
    monkeypatch.setenv("TZ", "America/Sao_Paulo")  # UTC-3
    time.tzset()
    history = build_ip_history("192.168.1.60", RECORDS, [], NOW)
    assert history.holdings[-1].start == datetime(2026, 9, 2, 5, 0)


def test_history_page_and_menus(settings, viewer_client):
    settings.leases_path.write_text(
        settings.leases_path.read_text()
        + "lease 192.168.1.50 {\n  starts 1 2026/08/31 08:00:00;\n  ends 1 2026/08/31 09:00:00;\n"
        "  binding state free;\n  hardware ethernet de:ad:be:ef:00:01;\n}\n"
    )
    page = viewer_client.get("/leases/192.168.1.50/history").text
    assert "00:11:22:33:44:55" in page and "de:ad:be:ef:00:01" in page and "192.168.1.0/255.255.255.0" in page
    answer = viewer_client.get("/leases/192.168.1.50/history?at=2026-08-31T08:30:00").text
    assert 'id="at-answer"' in answer and "Held by" in answer
    assert answer.index("de:ad:be:ef:00:01", answer.index('id="at-answer"')) < answer.index("Lease records")
    before = viewer_client.get("/leases/192.168.1.50/history?at=2026-08-01T00:00").text
    assert "oldest record the server still keeps" in before
    assert "not a valid date" in viewer_client.get("/leases/192.168.1.50/history?at=yesterday").text
    assert viewer_client.get("/leases/not-an-ip/history").status_code == 404
    assert "/leases/192.168.1.50/history" in viewer_client.get("/leases/192.168.1.50/menu").text
    # Every cell of the pool map offers it, free ones included.
    assert "/leases/192.168.1.150/history" in viewer_client.get("/subnets/192.168.1.0_255.255.255.0/map/192.168.1.150/menu").text
