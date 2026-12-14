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
    assert "Download the service list" in page and 'name="service"' not in page


def test_page_groups_services_by_category(catalogue, operator_client):
    page = operator_client.get("/dns/services").text
    assert page.index("Social networks") < page.index("TikTok") < page.index("Gaming") < page.index("Steam")
    assert "Block the whole category" in page and "2 rules skipped" in page
    assert '<svg' not in page.split("Social networks", 1)[1].split("Gaming", 1)[0]  # icons only as <img>


def test_blocking_services_goes_through_review_and_apply(catalogue, operator_client, commands):  # noqa: F811
    response = operator_client.post("/dns/services", data={"service": ["tiktok", "steam"]})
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
    assert 'value="tiktok" class="peer sr-only" checked' in page and 'value="facebook" class="peer sr-only" checked' not in page
    with Session(operator_client.app.state.engine) as session:
        entry = session.exec(select(AuditLog).where(AuditLog.action == "dns_blocked_services")).first()
    assert entry is not None and "+steam" in entry.detail

    submit(operator_client, "/dns/services", data={"service": ["steam"]})
    assert set(_live(catalogue).services) == {"steam"}


def test_rule_test_names_the_blocked_service(catalogue, operator_client):
    submit(operator_client, "/dns/services", data={"service": ["tiktok"]})
    result = operator_client.post("/dns/rules/test", data={"domain": "www.tiktok.com"}).text
    assert "Blocked" in result and "blocked service TikTok" in result


def test_service_dropped_from_the_list_stays_blocked_until_switched_off(catalogue, operator_client):
    config = _live(catalogue)
    config.services = {"oldservice": ["old.example"]}
    catalogue.unbound_conf_path.write_text(render_dns_config(config))
    page = operator_client.get("/dns/services").text
    assert "no longer in the service list" in page
    submit(operator_client, "/dns/services", data={"service": ["oldservice", "tiktok"]})
    assert _live(catalogue).services["oldservice"] == ["old.example"]
    submit(operator_client, "/dns/services", data={})
    assert _live(catalogue).services == {}


def test_rule_test_survives_an_unreadable_service_list(catalogue, operator_client):
    submit(operator_client, "/dns/services", data={"service": ["tiktok"]})
    (catalogue.data_dir / "dns-services.json").write_text("broken")
    result = operator_client.post("/dns/rules/test", data={"domain": "www.tiktok.com"}).text
    assert "blocked service tiktok" in result


def test_page_says_when_blocked_services_use_old_domains(catalogue, operator_client):
    notice = "The service list has changed since the blocked services were applied"
    submit(operator_client, "/dns/services", data={"service": ["tiktok"]})
    assert notice not in operator_client.get("/dns/services").text
    config = _live(catalogue)
    config.services["tiktok"] = ["tiktok.com"]  # as if the list gained domains since
    catalogue.unbound_conf_path.write_text(render_dns_config(config))
    assert notice in operator_client.get("/dns/services").text


def test_unchanged_selection_stages_nothing(catalogue, operator_client):
    response = operator_client.post("/dns/services", data={})
    assert response.headers["location"] == "/dns/services"


def test_viewer_cannot_change_blocked_services(catalogue, viewer_client):
    assert viewer_client.post("/dns/services", data={"service": ["tiktok"]}).status_code == 403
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
