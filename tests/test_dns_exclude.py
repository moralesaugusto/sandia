import pytest
from conftest import submit
from test_dns_routes import _live, commands, dns_settings  # noqa: F401

from sandia.dns.config_file import needs_restart, parse_dns_config, render_dns_config
from sandia.dns.model import Blocklist, DnsConfig


def _config(**kw) -> DnsConfig:
    return DnsConfig(
        listen=["0.0.0.0"],
        access=[("192.168.1.0/24", "allow"), ("10.0.0.0/8", "refuse")],
        rules=["||ads.example^"],
        services={"tiktok": ["tiktok.com"]},
        detect={"youtube": ["youtube.com"]},
        blocklists=[Blocklist("adaway.rpz.sandia", "", managed=True)],
        **kw,
    )


def test_without_exclusions_nothing_is_tagged():
    text = render_dns_config(_config())
    assert "sandia-filter" not in text and "define-tag" not in text


def test_an_excluded_client_gets_its_own_untagged_access_entry_and_filtering_is_tagged():
    text = render_dns_config(_config(exclude=["192.168.1.50"]))
    lines = [line.strip() for line in text.splitlines()]
    assert 'define-tag: "sandia-filter"' in lines
    assert 'access-control-tag: 192.168.1.0/24 "sandia-filter"' in lines
    assert "access-control: 192.168.1.50/32 allow" in lines  # the most specific entry wins, without the tag
    assert not any(line.startswith("access-control-tag: 192.168.1.50") for line in lines)
    # Unbound's built-in loopback rules are made explicit so they stay filtered.
    assert 'access-control-tag: 127.0.0.0/8 "sandia-filter"' in lines and 'access-control-tag: ::1/128 "sandia-filter"' in lines
    assert 'local-zone-tag: "ads.example." "sandia-filter"' in lines and 'local-zone-tag: "tiktok.com." "sandia-filter"' in lines
    assert 'tags: "sandia-filter"' in lines  # the blocklist
    assert not any(line.startswith('local-zone-tag: "youtube.com.') for line in lines)  # detection still applies
    parsed = parse_dns_config(text)
    assert parsed.exclude == ["192.168.1.50"] and parsed.access == [("192.168.1.0/24", "allow"), ("10.0.0.0/8", "refuse")]


@pytest.mark.parametrize(
    "entry, reason",
    [("10.0.0.5", "not allowed to use this resolver"), ("8.8.8.8", "not allowed"), ("nonsense", "not an IP address")],
)
def test_an_exclusion_must_be_a_client_of_this_resolver(entry, reason):
    with pytest.raises(ValueError, match=reason):
        render_dns_config(_config(exclude=[entry]))


def test_excluding_a_client_is_applied_with_a_reload():
    before = render_dns_config(_config())
    assert not needs_restart(before, render_dns_config(_config(exclude=["192.168.1.0/28"])))


def test_excluded_clients_from_the_rules_page(dns_settings, operator_client, commands):  # noqa: F811
    response = operator_client.post("/dns/exclude", data={"text": "127.0.0.9\n127.0.0.16/28\n\n127.0.0.9/32"})
    review = operator_client.get(response.headers["location"]).text
    assert "client excluded from filtering" in review
    submit(operator_client, "/dns/exclude", data={"text": "127.0.0.9\n127.0.0.16/28\n\n127.0.0.9/32"})
    assert _live(dns_settings).exclude == ["127.0.0.9", "127.0.0.16/28"]
    text = dns_settings.unbound_conf_path.read_text()
    assert "access-control: 127.0.0.9/32 allow" in text and 'local-zone-tag: "tracker.example." "sandia-filter"' in text
    assert "127.0.0.16/28" in operator_client.get("/dns/rules").text
    bad = operator_client.post("/dns/exclude", data={"text": "not-an-ip"}, follow_redirects=True).text
    assert "not-an-ip is not an IP address" in bad and _live(dns_settings).exclude == ["127.0.0.9", "127.0.0.16/28"]


def test_a_client_is_excluded_and_filtered_again_from_its_context_menu(dns_settings, operator_client, commands):  # noqa: F811
    menu = operator_client.get("/dns/menu?client=127.0.0.7").text
    assert "Exclude from filtering" in menu
    submit(operator_client, "/dns/exclude/quick", data={"client": "127.0.0.7", "action": "exclude"})
    assert _live(dns_settings).exclude == ["127.0.0.7"]
    menu = operator_client.get("/dns/menu?client=127.0.0.7").text
    assert "Excluded from filtering" in menu and "Filter this client again" in menu
    submit(operator_client, "/dns/exclude/quick", data={"client": "127.0.0.7", "action": "include"})
    assert _live(dns_settings).exclude == []
    assert "sandia-filter" not in dns_settings.unbound_conf_path.read_text()


def test_viewer_cannot_exclude_clients(dns_settings, viewer_client):  # noqa: F811
    assert viewer_client.post("/dns/exclude", data={"text": "127.0.0.9"}).status_code == 403
    assert viewer_client.post("/dns/exclude/quick", data={"client": "127.0.0.9", "action": "exclude"}).status_code == 403
    assert "Exclude from filtering" not in viewer_client.get("/dns/menu?client=127.0.0.9").text
