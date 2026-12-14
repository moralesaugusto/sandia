import shutil
from pathlib import Path

import httpx
import pytest
from conftest import submit
from sqlmodel import Session, select
from test_dns_routes import _live, commands, dns_settings  # noqa: F401

from sandia.dns import services
from sandia.dns.config_file import parse_dns_config, render_dns_config
from sandia.dns.model import DnsConfig
from sandia.models import AuditLog

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def catalogue(dns_settings):  # noqa: F811
    shutil.copy(FIXTURES / "sample_services.json", dns_settings.data_dir / "dns-services.json")
    return dns_settings


def test_catalogue_keeps_plain_domains_and_counts_what_unbound_cannot_do():
    by_id = {s.id: s for s in services.parse_catalogue((FIXTURES / "sample_services.json").read_text())}
    assert by_id["tiktok"].domains == ["tiktok.com", "tiktokv.com"] and by_id["tiktok"].skipped == 1
    assert by_id["facebook"].domains == ["facebook.com", "fbcdn-a.akamaihd.net", "fb.me"]
    assert by_id["steam"].domains == ["steampowered.com", "mask.steam.example"] and by_id["steam"].skipped == 2
    assert by_id["tiktok"].icon.startswith("data:image/svg+xml;base64,") and by_id["steam"].icon == ""
    assert by_id["steam"].group == "gaming"


def test_catalogue_that_is_not_a_services_list_is_refused():
    with pytest.raises(services.CatalogueError):
        services.parse_catalogue('{"something": []}')


@pytest.mark.parametrize(
    "text",
    [
        '{"blocked_services": 5}',
        '{"blocked_services": [{"id": "a", "rules": null}]}',
        '{"blocked_services": [{"id": "a", "rules": "||x.com^"}]}',
    ],
)
def test_malformed_catalogue_is_refused_not_a_crash(text):
    with pytest.raises(services.CatalogueError):
        services.parse_catalogue(text)


def test_service_without_a_name_is_shown_by_its_id():
    (service,) = services.parse_catalogue('{"blocked_services": [{"id": "a", "name": null, "rules": ["||x.com^"]}]}')
    assert service.name == "a"


def test_blocked_services_round_trip_and_are_enforced():
    config = DnsConfig(rules=["@@||www.facebook.com^"], services={"facebook": ["facebook.com", "fb.me"], "empty": []})
    text = render_dns_config(config)
    assert 'local-zone: "facebook.com." always_nxdomain' in text
    assert 'local-zone: "www.facebook.com." transparent' in text  # a custom allow still wins
    back = parse_dns_config(text)
    assert back.services == config.services and back.rules == config.rules


def test_service_ids_and_domains_are_checked_before_writing():
    with pytest.raises(ValueError):
        render_dns_config(DnsConfig(services={"bad id": ["x.example"]}))
    with pytest.raises(ValueError):
        render_dns_config(DnsConfig(services={"x": ['evil.example." always_transparent']}))


def test_page_offers_a_download_before_there_is_a_list(dns_settings, operator_client):  # noqa: F811
    page = operator_client.get("/dns/services").text
    assert "Download the service list" in page and 'name="mode.' not in page


def test_page_groups_services_by_category(catalogue, operator_client):
    page = operator_client.get("/dns/services").text
    assert page.index("Social networks") < page.index("TikTok") < page.index("Gaming") < page.index("Steam")
    assert "Whole category" in page and "2 rules skipped" in page
    assert '<svg' not in page.split("Social networks", 1)[1].split("Gaming", 1)[0]  # icons only as <img>


def test_blocking_services_goes_through_review_and_apply(catalogue, operator_client, commands):  # noqa: F811
    response = operator_client.post("/dns/services", data={"mode.tiktok": "block", "mode.steam": "block"})
    location = response.headers["location"]
    assert location.startswith("/config/review/")
    review = operator_client.get(location).text
    assert "+ blocked service: steam" in review and "+ blocked service: tiktok" in review
    operator_client.post(f"{location}/apply")
    live = _live(catalogue)
    assert live.services == {"steam": ["steampowered.com", "mask.steam.example"], "tiktok": ["tiktok.com", "tiktokv.com"]}
    assert live.rules == ["||tracker.example^"]  # custom rules untouched
    assert 'local-zone: "tiktok.com." always_nxdomain' in catalogue.unbound_conf_path.read_text()
    page = operator_client.get("/dns/services").text
    assert 'name="mode.tiktok" value="block" class="peer sr-only" checked' in page
    assert 'name="mode.facebook" value="off" class="peer sr-only" checked' in page
    with Session(operator_client.app.state.engine) as session:
        entry = session.exec(select(AuditLog).where(AuditLog.action == "dns_blocked_services")).first()
    assert entry is not None and "steam block" in entry.detail

    submit(operator_client, "/dns/services", data={"mode.steam": "block"})
    assert set(_live(catalogue).services) == {"steam"}


def test_rule_test_names_the_blocked_service(catalogue, operator_client):
    submit(operator_client, "/dns/services", data={"mode.tiktok": "block"})
    result = operator_client.post("/dns/rules/test", data={"domain": "www.tiktok.com"}).text
    assert "Blocked" in result and "blocked service TikTok" in result


def test_service_dropped_from_the_list_stays_blocked_until_switched_off(catalogue, operator_client):
    config = _live(catalogue)
    config.services = {"oldservice": ["old.example"]}
    catalogue.unbound_conf_path.write_text(render_dns_config(config))
    page = operator_client.get("/dns/services").text
    assert "no longer in the service list" in page
    submit(operator_client, "/dns/services", data={"mode.oldservice": "block", "mode.tiktok": "block"})
    assert _live(catalogue).services["oldservice"] == ["old.example"]
    submit(operator_client, "/dns/services", data={})
    assert _live(catalogue).services == {}


def test_rule_test_survives_an_unreadable_service_list(catalogue, operator_client):
    submit(operator_client, "/dns/services", data={"mode.tiktok": "block"})
    (catalogue.data_dir / "dns-services.json").write_text("broken")
    result = operator_client.post("/dns/rules/test", data={"domain": "www.tiktok.com"}).text
    assert "blocked service tiktok" in result


def test_page_says_when_blocked_services_use_old_domains(catalogue, operator_client):
    notice = "The service list has changed since the services were applied"
    submit(operator_client, "/dns/services", data={"mode.tiktok": "block"})
    assert notice not in operator_client.get("/dns/services").text
    config = _live(catalogue)
    config.services["tiktok"] = ["tiktok.com"]  # as if the list gained domains since
    catalogue.unbound_conf_path.write_text(render_dns_config(config))
    assert notice in operator_client.get("/dns/services").text


def test_unchanged_selection_stages_nothing(catalogue, operator_client):
    response = operator_client.post("/dns/services", data={})
    assert response.headers["location"] == "/dns/services"


def test_viewer_cannot_change_blocked_services(catalogue, viewer_client):
    assert viewer_client.post("/dns/services", data={"mode.tiktok": "block"}).status_code == 403
    assert "disabled" in viewer_client.get("/dns/services").text


def test_download_saves_the_catalogue(dns_settings, operator_client, monkeypatch):  # noqa: F811
    body = (FIXTURES / "sample_services.json").read_bytes()
    real = httpx.AsyncClient

    def fake_client(**kwargs):
        return real(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=body)), **kwargs)

    monkeypatch.setattr(services.httpx, "AsyncClient", fake_client)
    operator_client.post("/dns/services/catalogue")
    assert services.load_catalogue(dns_settings).by_id()["tiktok"].name == "TikTok"


def test_failed_download_keeps_the_old_catalogue(catalogue, operator_client, monkeypatch):
    real = httpx.AsyncClient

    def fake_client(**kwargs):
        return real(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=b"<html>")), **kwargs)

    monkeypatch.setattr(services.httpx, "AsyncClient", fake_client)
    operator_client.post("/dns/services/catalogue")
    assert len(services.load_catalogue(catalogue).services) == 3


def test_rule_tester_survives_a_hand_written_rule_with_extra_spaces(catalogue, operator_client):
    text = catalogue.unbound_conf_path.read_text().replace("# rule: ||tracker.example^", "# rule:  ||tracker.example^")
    catalogue.unbound_conf_path.write_text(text)
    result = operator_client.post("/dns/rules/test", data={"domain": "tracker.example"})
    assert result.status_code == 200 and "||tracker.example^" in result.text


def test_sidebar_search_finds_blocked_services(catalogue, operator_client):
    assert 'href="/dns/services"' in operator_client.get("/search/suggest", params={"q": "gaming"}).text


def test_viewer_cannot_change_the_update_schedule(catalogue, viewer_client):
    assert viewer_client.post("/dns/services/schedule", data={"schedule": "daily"}).status_code == 403


def test_update_schedule_is_saved(catalogue, operator_client):
    submit(operator_client, "/dns/services/schedule", data={"schedule": "nope"})
    assert services.load_schedule(catalogue) == "off"
    submit(operator_client, "/dns/services/schedule", data={"schedule": "daily"})
    assert services.load_schedule(catalogue) == "daily"
    assert '<option value="daily" selected>' in operator_client.get("/dns/services").text


@pytest.fixture
def scheduled(catalogue, monkeypatch, app):
    """A daily schedule, a list downloaded two days ago, and TikTok blocked with an old domain list."""
    import os
    import time

    monkeypatch.setattr(services, "_last_try", 0.0)
    monkeypatch.setattr(services, "_failed_text", "")
    body = (FIXTURES / "sample_services.json").read_bytes()
    real = httpx.AsyncClient

    def fake_client(**kwargs):
        return real(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=body)), **kwargs)

    monkeypatch.setattr(services.httpx, "AsyncClient", fake_client)
    services.save_schedule(catalogue, "daily")
    old = time.time() - 2 * 86400
    os.utime(catalogue.data_dir / "dns-services.json", (old, old))
    config = _live(catalogue)
    config.services = {"tiktok": ["tiktok.com"]}
    catalogue.unbound_conf_path.write_text(render_dns_config(config))
    return app.state.engine


def test_scheduled_update_downloads_and_applies_new_domains(catalogue, scheduled, commands):  # noqa: F811
    import asyncio
    import time

    asyncio.run(services.update_if_due(catalogue, scheduled))
    assert time.time() - (catalogue.data_dir / "dns-services.json").stat().st_mtime < 60
    assert _live(catalogue).services["tiktok"] == services.load_catalogue(catalogue).by_id()["tiktok"].domains
    with Session(scheduled) as session:
        actions = {(a.action, a.success) for a in session.exec(select(AuditLog))}
    assert ("dns_services_catalogue", True) in actions and ("dns_blocked_services_update", True) in actions


def test_scheduled_update_waits_while_a_change_can_be_rolled_back(catalogue, scheduled, monkeypatch):
    import asyncio

    monkeypatch.setattr(services, "rollback_offer", lambda settings, target: object())
    asyncio.run(services.update_if_due(catalogue, scheduled))
    assert _live(catalogue).services == {"tiktok": ["tiktok.com"]}


def test_no_scheduled_update_when_off(catalogue, scheduled):
    import asyncio

    services.save_schedule(catalogue, "off")
    asyncio.run(services.update_if_due(catalogue, scheduled))
    assert _live(catalogue).services == {"tiktok": ["tiktok.com"]}


def test_scheduled_task_survives_an_unreadable_list(catalogue, scheduled, monkeypatch):
    import asyncio

    (catalogue.data_dir / "dns-services.json").write_text("broken")
    services.save_schedule(catalogue, "weekly")
    monkeypatch.setattr(services, "_last_try", 9e18)  # not due: the broken file is read as it is

    async def stop(seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(services.asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):  # reached the sleep: the error was logged, not raised
        asyncio.run(services.update_forever(catalogue, scheduled))


@pytest.mark.parametrize("path", ["/dns/rules", "/dns/services", "/dns/blocklists"])
def test_filtering_is_one_sidebar_entry_with_a_tab_per_page(catalogue, viewer_client, path):
    page = viewer_client.get(path).text
    assert ">Filtering<" in page.replace("\n", "").replace(" ", "")
    nav = page.split('data-nav-group="globe"')[1].split("</details>")[0]
    assert 'href="/dns/services"' not in nav and 'href="/dns/blocklists"' not in nav  # one entry, not three
    assert "ring-emerald-500/30" in nav.split('href="/dns/rules"')[1].split("</a>")[0]  # and it is highlighted
    tabs = page.split('role="tablist"')[1].split("</div>")[0]
    assert tabs.count('role="tab"') == 3
    assert f'href="{path}" role="tab" aria-selected="true"' in tabs
