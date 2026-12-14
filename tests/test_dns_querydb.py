import os
import time

import pytest
from conftest import submit
from test_dns_routes import _live, commands, dns_settings  # noqa: F401
from test_dns_services import catalogue  # noqa: F401

from sandia.dns import querydb
from sandia.dns.config_file import detect_zones, parse_dns_config, render_dns_config
from sandia.dns.ctrl import UnboundControlError
from sandia.dns.model import DnsConfig
from sandia.dns.querylog import filter_queries


def _line(epoch: int, message: str) -> str:
    return f"[{epoch}] unbound[1:0] {message}\n"


def _query(epoch: int, client: str, name: str, rcode: str = "NOERROR") -> str:
    return _line(epoch, f"query: {client} {name}. A IN") + _line(epoch, f"reply: {client} {name}. A IN {rcode} 0.010000 0 60")


@pytest.fixture
def log(settings, tmp_path):
    settings.dns_log_path = tmp_path / "unbound.log"
    settings.dns_log_path.write_text("")
    return settings


def _names(settings):
    return [q.name for q in querydb.load(settings)]


def test_only_new_complete_lines_are_read_and_nothing_twice(log):
    now = int(time.time())
    with log.dns_log_path.open("a") as f:
        f.write(_query(now, "10.0.0.1", "a.example") + _line(now, "query: 10.0.0.1 b.example. A IN") + "[1")  # a line cut off
    assert querydb.ingest(log) is None
    assert _names(log) == ["a.example"]
    with log.dns_log_path.open("a") as f:
        f.write(f"{now}] unbound[1:0] info: b.example. always_nxdomain 10.0.0.1@5000 b.example. A IN\n")
        f.write(_line(now, "reply: 10.0.0.1 b.example. A IN NXDOMAIN 0.000000 1 40"))
    querydb.ingest(log)
    querydb.ingest(log)
    queries = querydb.load(log)
    assert [q.name for q in queries] == ["a.example", "b.example"]
    assert queries[1].blocked_by == "b.example" and queries[1].action == "always_nxdomain"  # matched across two reads


def test_the_read_position_survives_a_restart(log):
    now = int(time.time())
    log.dns_log_path.write_text(_query(now, "10.0.0.1", "a.example"))
    querydb.ingest(log)
    querydb._pending.clear()  # a restarted Sandia starts with nothing in memory
    with log.dns_log_path.open("a") as f:
        f.write(_query(now, "10.0.0.2", "b.example"))
    querydb.ingest(log)
    assert _names(log) == ["a.example", "b.example"]


def test_a_detect_zone_marks_the_query_without_blocking_it(log):
    now = int(time.time())
    log.dns_log_path.write_text(
        _line(now, "query: 10.0.0.1 www.youtube.com. A IN")
        + _line(now, "info: youtube.com. inform 10.0.0.1@41597 www.youtube.com. A IN")
        + _line(now, "reply: 10.0.0.1 www.youtube.com. A IN NOERROR 0.020000 0 76")
        + _query(now, "10.0.0.1", "example.com")
    )
    queries, unavailable = querydb.load_dns_queries(log)
    assert unavailable is None
    youtube = queries[0]
    assert youtube.detected_by == "youtube.com" and youtube.blocked_by is None and youtube.rcode == "NOERROR"
    assert [q.name for q in filter_queries(queries, status="detected")] == ["www.youtube.com"]
    assert [q.name for q in filter_queries(queries, status="allowed")] == ["example.com", "www.youtube.com"]


def test_a_missing_log_file_is_reported_and_stored_queries_still_shown(log):
    log.dns_log_path.write_text(_query(int(time.time()), "10.0.0.1", "a.example"))
    querydb.ingest(log)
    log.dns_log_path.unlink()
    queries, unavailable = querydb.load_dns_queries(log)
    assert [q.name for q in queries] == ["a.example"] and "does not exist yet" in unavailable


def test_rotation_renames_the_file_reopens_the_log_and_loses_nothing(log, monkeypatch):
    now = int(time.time())
    calls = []

    async def fake_control(settings, *args):
        calls.append(args)
        return "ok"

    monkeypatch.setattr(querydb, "run_control", fake_control)
    querydb.save_rotate_mb(log, 10)
    log.dns_log_path.write_text(_query(now, "10.0.0.1", "a.example"))
    querydb.ingest(log)
    import asyncio

    assert asyncio.run(querydb.rotate_if_due(log)) is False  # small: left alone
    monkeypatch.setattr(querydb, "rotate_mb", lambda settings: 0)
    with log.dns_log_path.open("a") as f:
        f.write(_query(now, "10.0.0.1", "b.example"))  # written but not read yet
    assert asyncio.run(querydb.rotate_if_due(log)) is True
    assert calls == [("log_reopen",)]
    rotated = log.dns_log_path.with_name("unbound.log.1")
    assert rotated.exists() and not log.dns_log_path.exists()
    with rotated.open("a") as f:
        f.write(_query(now, "10.0.0.1", "c.example"))  # Unbound wrote before it reopened
    log.dns_log_path.write_text(_query(now, "10.0.0.1", "d.example"))  # its new file
    querydb.ingest(log)
    querydb.ingest(log)
    assert _names(log) == ["a.example", "b.example", "c.example", "d.example"]


def test_rotation_is_undone_when_unbound_cannot_reopen_its_log(log, monkeypatch):
    import asyncio

    async def failing_control(settings, *args):
        raise UnboundControlError("socket missing")

    monkeypatch.setattr(querydb, "run_control", failing_control)
    monkeypatch.setattr(querydb, "rotate_mb", lambda settings: 0)
    log.dns_log_path.write_text(_query(int(time.time()), "10.0.0.1", "a.example"))
    with pytest.raises(UnboundControlError):
        asyncio.run(querydb.rotate_if_due(log))
    assert log.dns_log_path.exists() and not log.dns_log_path.with_name("unbound.log.1").exists()


def test_clear_deletes_every_query_and_does_not_read_them_again(log):
    log.dns_log_path.write_text(_query(int(time.time()), "10.0.0.1", "a.example"))
    querydb.clear(log)
    assert _names(log) == [] and querydb.size(log)["rows"] == 0
    with log.dns_log_path.open("a") as f:
        f.write(_query(int(time.time()), "10.0.0.1", "b.example"))
    querydb.ingest(log)
    assert _names(log) == ["b.example"]


def test_prune_drops_queries_older_than_the_retention(log):
    old = int(time.time()) - 40 * 86400
    log.dns_log_path.write_text(_query(old, "10.0.0.1", "old.example") + _query(int(time.time()), "10.0.0.1", "new.example"))
    querydb.ingest(log)
    querydb.prune(log)
    assert querydb.size(log)["rows"] == 1


def test_detect_renders_inform_zones_and_a_block_wins():
    config = DnsConfig(
        listen=["127.0.0.1"],
        rules=["||ads.youtube.com^", "||googlevideo.com^"],
        services={"tiktok": ["tiktok.com"]},
        detect={"youtube": ["youtube.com", "googlevideo.com"]},
        blocklists=[],
    )
    text = render_dns_config(config)
    assert 'local-zone: "youtube.com." inform' in text
    assert 'local-zone: "googlevideo.com." always_nxdomain' in text and 'googlevideo.com." inform' not in text
    assert detect_zones(config) == ["youtube.com"]
    assert parse_dns_config(text).detect == config.detect
    assert 'logfile: "/var/lib/unbound/unbound.log"' in text and "use-syslog: no" in text
    config.detect["tiktok"] = ["tiktok.com"]
    with pytest.raises(ValueError, match="blocked and detected"):
        render_dns_config(config)


def test_detect_mode_from_the_services_page_reaches_the_query_log(catalogue, operator_client, commands):  # noqa: F811
    submit(operator_client, "/dns/services", data={"mode.tiktok": "detect", "mode.steam": "block", "mode.facebook": "off"})
    live = _live(catalogue)
    assert live.detect == {"tiktok": ["tiktok.com", "tiktokv.com"]} and set(live.services) == {"steam"}
    assert 'local-zone: "tiktok.com." inform' in catalogue.unbound_conf_path.read_text()
    page = operator_client.get("/dns/services").text
    assert 'name="mode.tiktok" value="detect" class="peer sr-only" checked' in page
    now = int(time.time())
    catalogue.dns_log_path.write_text(
        _line(now, "query: 192.168.1.9 www.tiktok.com. A IN")
        + _line(now, "info: tiktok.com. inform 192.168.1.9@4000 www.tiktok.com. A IN")
        + _line(now, "reply: 192.168.1.9 www.tiktok.com. A IN NOERROR 0.020000 0 76")
    )
    os.utime(catalogue.dns_log_path)
    table = operator_client.get("/dns/queries/table?state=detected").text
    assert "www.tiktok.com" in table and "Detected service TikTok" in table
    overview = operator_client.get("/dns?range=1h").text
    assert "Detected services" in overview and "TikTok" in overview.split("Detected services", 1)[1]


def test_settings_page_rotates_and_clears(dns_settings, operator_client):  # noqa: F811
    page = operator_client.get("/dns/settings").text
    assert "Rotate the log file at" in page and 'name="mb" value="50"' in page and 'max="2048"' in page
    assert "Clear query database" in page and "queries stored" in page
    operator_client.post("/dns/log/rotate", data={"mb": "300"})
    assert querydb.rotate_mb(dns_settings) == 300  # any size, not only the suggestions
    operator_client.post("/dns/log/rotate", data={"mb": "2048"})
    assert querydb.rotate_mb(dns_settings) == 2048
    for too_big_or_small in ("2049", "0"):
        refused = operator_client.post("/dns/log/rotate", data={"mb": too_big_or_small}, follow_redirects=True).text
        assert "between 1 and 2048 MB" in refused and querydb.rotate_mb(dns_settings) == 2048
    response = operator_client.post("/dns/log/clear", data={"back": "/dns/settings"})
    assert response.headers["location"] == "/dns/settings" and querydb.size(dns_settings)["rows"] == 0


def test_viewer_cannot_change_the_rotation(dns_settings, viewer_client):  # noqa: F811
    assert viewer_client.post("/dns/log/rotate", data={"mb": "100"}).status_code == 403


def test_an_install_logging_to_the_journal_is_offered_the_move(dns_settings, operator_client, commands):  # noqa: F811
    text = dns_settings.unbound_conf_path.read_text()
    old = text.replace("  use-syslog: no\n", "  use-syslog: yes\n").replace('  logfile: "/var/lib/unbound/unbound.log"\n', "")
    dns_settings.unbound_conf_path.write_text(old)
    assert "still writes its query log to the system journal" in operator_client.get("/dns/queries").text
    submit(operator_client, "/dns/log/move")
    assert 'logfile: "/var/lib/unbound/unbound.log"' in dns_settings.unbound_conf_path.read_text()
    assert "system journal" not in operator_client.get("/dns/queries").text


def test_identical_queries_in_flight_each_keep_their_mark(log):
    now = int(time.time())
    inform = _line(now, "info: youtube.com. inform 10.0.0.1@4000 www.youtube.com. A IN")
    reply = _line(now, "reply: 10.0.0.1 www.youtube.com. A IN NOERROR 0.010000 0 60")
    log.dns_log_path.write_text(inform + inform + reply + inform + reply + reply)
    querydb.ingest(log)
    assert [q.detected_by for q in querydb.load(log)] == ["youtube.com"] * 3


def test_query_log_names_the_service_and_category_and_filters_by_category(catalogue, operator_client, commands):  # noqa: F811
    submit(operator_client, "/dns/services", data={"mode.tiktok": "detect", "mode.steam": "block"})
    now = int(time.time())
    catalogue.dns_log_path.write_text(
        _line(now, "info: tiktok.com. inform 192.168.1.9@4000 www.tiktok.com. A IN")
        + _line(now, "reply: 192.168.1.9 www.tiktok.com. A IN NOERROR 0.020000 0 76")
        + _line(now, "info: steampowered.com. always_nxdomain 192.168.1.9@4001 store.steampowered.com. A IN")
        + _line(now, "reply: 192.168.1.9 store.steampowered.com. A IN NXDOMAIN 0.000000 1 40")
        + _query(now, "192.168.1.9", "example.com")
    )
    page = operator_client.get("/dns/queries").text
    assert 'name="category"' in page and "Social networks" in page and "Gaming" in page
    table = operator_client.get("/dns/queries/table").text
    assert ">TikTok<" in table and ">Steam<" in table
    gaming = operator_client.get("/dns/queries/table?category=gaming").text
    assert "store.steampowered.com" in gaming and "www.tiktok.com" not in gaming and "example.com" not in gaming
    social = operator_client.get("/dns/queries/table?category=social_network").text
    assert "www.tiktok.com" in social and "store.steampowered.com" not in social


def test_overview_lists_top_services_and_categories(catalogue, operator_client, commands):  # noqa: F811
    submit(operator_client, "/dns/services", data={"mode.tiktok": "detect", "mode.steam": "block"})
    now = int(time.time())
    steam = _line(now, "info: steampowered.com. always_nxdomain 192.168.1.9@4001 store.steampowered.com. A IN") + _line(
        now, "reply: 192.168.1.9 store.steampowered.com. A IN NXDOMAIN 0.000000 1 40"
    )
    tiktok = _line(now, "info: tiktok.com. inform 192.168.1.9@4000 www.tiktok.com. A IN") + _line(
        now, "reply: 192.168.1.9 www.tiktok.com. A IN NOERROR 0.020000 0 76"
    )
    catalogue.dns_log_path.write_text(steam * 3 + tiktok)
    page = operator_client.get("/dns?range=1h").text
    services_box = page.split("Top services", 1)[1].split("Top categories", 1)[0]
    assert services_box.index("Steam") < services_box.index("TikTok") and "3 blocked" in services_box
    categories_box = page.split("Top categories", 1)[1]
    assert categories_box.index("Gaming") < categories_box.index("Social networks")
    assert "/dns/queries?category=gaming" in categories_box
