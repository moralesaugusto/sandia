import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from conftest import login, make_client, submit
from sqlmodel import Session, select

from sandia.dhcpd import apply as apply_module
from sandia.dns.config_file import parse_dns_config, render_dns_config
from sandia.dns.lists import ListState, save_state
from sandia.dns.model import DEFAULT_LISTS, DnsConfig
from sandia.models import AuditLog

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def dns_settings(settings, tmp_path):
    folder = tmp_path / "unbound"
    folder.mkdir(mode=0o755)
    folder.chmod(0o755)  # Sandia refuses to write into a group-writable directory
    settings.dns_enabled = True
    settings.unbound_conf_path = folder / "zz-sandia.conf"
    # An existing, locked-down install: loopback only and no lists (the fresh-install defaults are open).
    config = DnsConfig(listen=["127.0.0.1"], access=[("127.0.0.0/8", "allow")], rules=["||tracker.example^"], blocklists=[])
    settings.unbound_conf_path.write_text(render_dns_config(config))
    save_state(settings, ListState(dismissed=list(DEFAULT_LISTS)))  # the default lists are tested on their own
    settings.unbound_tls_dir = folder
    settings.unbound_control_socket = folder / "control"
    # The fixture's lines have no year; date them two days ago so they are inside the
    # default retention and outside a 24 hour one, whatever time of day the test runs.
    two_days_ago = f"{datetime.now() - timedelta(days=2):%b %d}"
    text = re.sub(r"(?m)^[A-Z][a-z]{2} +\d+ ", two_days_ago + " ", (FIXTURES / "sample_unbound.log").read_text())
    settings.dns_log_path = tmp_path / "unbound.log"
    settings.dns_log_path.write_text(text)
    return settings


@pytest.fixture
def commands(monkeypatch):
    """Every external command the pipeline runs, with the test double still answering."""
    seen = []
    original = apply_module._run

    async def spy(*args):
        seen.append(args)
        return await original(*args)

    monkeypatch.setattr(apply_module, "_run", spy)
    return seen


def _live(settings):
    return parse_dns_config(settings.unbound_conf_path.read_text())


def test_dns_pages_say_how_to_install_unbound_when_it_is_missing(admin_client):
    page = admin_client.get("/dns")
    assert page.status_code == 404
    assert "not installed" in page.text and "./install.sh --with unbound" in page.text
    assert "Query Log" in page.text  # the menu is still there


def test_dhcp_pages_say_how_to_install_kea_when_it_is_missing(admin_client, settings):
    settings.dhcp_mode = "0"
    page = admin_client.get("/subnets")
    assert page.status_code == 200 and "./install.sh --with kea" in page.text
    assert "./install.sh --with kea" not in admin_client.get("/about").text


def test_overview_and_query_log_render_from_the_log(dns_settings, viewer_client):
    page = viewer_client.get("/dns")
    assert page.status_code == 200
    assert "Top queried domains" in page.text
    log = viewer_client.get("/dns/queries?state=blocked")
    assert "ads.example" in log.text and "nas.lan.test" not in log.text
    table = viewer_client.get("/dns/queries/table?q=debian")
    assert "debian.org" in table.text and "example.com" not in table.text


def test_context_menu_offers_block_and_explains_rule_state(dns_settings, operator_client, app):
    menu = operator_client.get("/dns/menu?name=a.tracker.example&client=127.0.0.1")
    assert "Blocked by rule" in menu.text and "||tracker.example^" in menu.text
    assert "Block this domain" not in menu.text and "Allow this domain" in menu.text
    listed = operator_client.get("/dns/menu?name=x.example&by=rpz:ads")
    assert "Allow rules do not override blocklists" in listed.text and "Allow this domain" not in listed.text
    viewer = make_client(app)
    login(viewer, "viewer", "viewer-pass-123")
    assert "Block this domain" not in viewer.get("/dns/menu?name=x.example").text


def test_quick_block_goes_through_review_and_apply(dns_settings, operator_client, commands):
    response = operator_client.post("/dns/rules/quick", data={"action": "block", "domain": "Ads.Other.Example"})
    location = response.headers["location"]
    assert location.startswith("/config/review/")
    review = operator_client.get(location)
    assert "+ rule: ||ads.other.example^" in review.text
    assert "Unbound will be restarted" in review.text  # no control socket yet
    assert "||ads.other.example^" not in dns_settings.unbound_conf_path.read_text()

    operator_client.post(f"{location}/apply")
    assert _live(dns_settings).rules == ["||tracker.example^", "||ads.other.example^"]
    assert ("unbound-checkconf",) in commands  # the whole installed tree is checked too
    assert ("systemctl", "restart", "unbound") in commands
    assert 'name="target" value="dns"' in operator_client.get("/dns").text  # the rollback banner is for DNS


def test_reload_without_restart_when_only_rules_change(dns_settings, operator_client, commands):
    dns_settings.unbound_control_socket.touch()
    config = _live(dns_settings)
    config.rules.append("||more.example^")
    location = operator_client.post("/dns/rules", data={"text": "\n".join(config.rules), "block_mode": "nxdomain"}).headers["location"]
    assert "reload the configuration and keep its cache" in operator_client.get(location).text
    operator_client.post(f"{location}/apply")
    assert any(c[0] == "unbound-control" and c[-1] == "reload_keep_cache" for c in commands)
    assert not any(c[:2] == ("systemctl", "restart") for c in commands)


def test_invalid_rule_is_reported_per_line_and_nothing_is_staged(dns_settings, operator_client):
    response = operator_client.post("/dns/rules", data={"text": "||ok.example^\n||*.bad^\nexample.com", "block_mode": "nxdomain"})
    assert response.status_code == 422
    assert "Line 2:" in response.text and "Line 3:" in response.text and "Line 1:" not in response.text


def test_rollback_restores_the_previous_dns_file(dns_settings, operator_client):
    before = dns_settings.unbound_conf_path.read_text()
    operator_client.post("/dns/rules/quick", data={"action": "block", "domain": "x.example"})
    location = operator_client.post("/dns/rules/quick", data={"action": "block", "domain": "y.example"}).headers["location"]
    operator_client.post(f"{location}/apply")
    assert "y.example" in dns_settings.unbound_conf_path.read_text()
    response = operator_client.post("/config/rollback", data={"target": "dns", "next_url": "/dns"})
    assert response.status_code == 303
    assert dns_settings.unbound_conf_path.read_text() == before


def test_failed_validation_leaves_the_live_file_alone(dns_settings, operator_client, app):
    before = dns_settings.unbound_conf_path.read_text()
    response = operator_client.post("/dns/raw/apply", data={"text": before + "  bogus-directive: 1\n"})
    location = response.headers["location"]
    assert "unknown keyword" in operator_client.get(location).text
    result = operator_client.post(f"{location}/apply")
    assert result.headers["location"] == "/dns/raw"
    assert dns_settings.unbound_conf_path.read_text() == before
    with Session(app.state.engine) as session:
        assert session.exec(select(AuditLog).where(AuditLog.action == "dns_raw_config_apply_failed")).first()


def test_failed_reload_restores_the_old_file_and_reloads_it(dns_settings, operator_client, monkeypatch):
    dns_settings.unbound_control_socket.touch()
    before = dns_settings.unbound_conf_path.read_text()
    original = apply_module._run
    calls = []

    async def flaky(*args):
        if args[:1] == ("unbound-control",):
            calls.append(args)
            if len(calls) == 1:
                return apply_module.CommandResult(ok=False, stdout="", stderr="error: reload failed (test double)")
        return await original(*args)

    monkeypatch.setattr(apply_module, "_run", flaky)
    location = operator_client.post("/dns/rules/quick", data={"action": "block", "domain": "z.example"}).headers["location"]
    operator_client.post(f"{location}/apply")
    assert dns_settings.unbound_conf_path.read_text() == before
    assert len(calls) == 2  # the failed reload, then the reload of the restored file
    assert operator_client.get("/dns").status_code == 200


def test_viewer_cannot_change_anything(dns_settings, viewer_client):
    for url, data in [("/dns/rules/quick", {"action": "block", "domain": "a.example"}), ("/dns/rules", {"text": "", "block_mode": "nxdomain"}), ("/dns/flush", {}), ("/dns/service/restart", {})]:
        assert viewer_client.post(url, data=data).status_code == 403, url


def test_operator_cannot_enable_or_disable_the_service(dns_settings, operator_client):
    assert operator_client.post("/dns/service/disable").status_code == 403
    assert operator_client.post("/dns/service/restart").status_code == 303


def test_records_blocklists_and_settings_edit_the_managed_file(dns_settings, admin_client):
    submit(admin_client, "/dns/records", data={"name": "NAS.lan", "type": "A", "value": "192.168.1.50", "ttl": "300", "ptr": "on"})
    submit(admin_client, "/dns/blocklists", data={"name": "ads", "url": "https://example.org/ads.rpz", "kind": "rpz"})
    submit(
        admin_client,
        "/dns/settings",
        data={"listen": "0.0.0.0\n::", "access": "192.168.0.0/16 allow\n127.0.0.0/8", "upstreams_encrypted": "1.1.1.1 cloudflare-dns.com", "cache_min_ttl": "0", "cache_max_ttl": "3600", "msg_cache_size": "8m", "rrset_cache_size": "16m", "dot": "on", "doh": "on", "log_queries": "on"},
    )
    live = _live(dns_settings)
    assert [(r.name, r.value, r.ptr) for r in live.records] == [("nas.lan", "192.168.1.50", True)]
    assert [b.name for b in live.blocklists] == ["ads"]
    assert live.listen == ["0.0.0.0", "::"] and live.access == [("192.168.0.0/16", "allow"), ("127.0.0.0/8", "allow")]
    assert live.dot and live.doh and live.upstreams[0].tls_name == "cloudflare-dns.com"
    assert live.cache_max_ttl == 3600 and live.msg_cache_size == "8m"
    # A certificate was created for DoT/DoH and is referenced by the config.
    assert Path(live.tls_cert).exists() and Path(live.tls_key).exists()
    assert "self-signed" in admin_client.get("/dns/settings").text.lower() or "Self-signed" in admin_client.get("/dns/settings").text
    # Rules keep working on a file that now has everything.
    assert _live(dns_settings).rules == ["||tracker.example^"]


def test_opening_the_resolver_to_everyone_is_flagged_on_review(dns_settings, admin_client):
    response = admin_client.post("/dns/settings", data={"listen": "0.0.0.0", "access": "0.0.0.0/0 allow", "cache_min_ttl": "0", "cache_max_ttl": "86400", "msg_cache_size": "4m", "rrset_cache_size": "8m"})
    assert "open resolver" in admin_client.get(response.headers["location"]).text


def test_backups_list_and_restore_dns_files(dns_settings, operator_client):
    first = dns_settings.unbound_conf_path.read_text()
    location = operator_client.post("/dns/rules/quick", data={"action": "block", "domain": "q.example"}).headers["location"]
    operator_client.post(f"{location}/apply")
    page = operator_client.get("/backups")
    name = next(line.split('action="/backups/')[1].split("/restore")[0] for line in page.text.splitlines() if "zz-sandia.conf." in line and "/restore" in line)
    restore = operator_client.post(f"/backups/{name}/restore")
    assert operator_client.get(restore.headers["location"]).status_code == 200
    operator_client.post(f"{restore.headers['location']}/apply")
    assert dns_settings.unbound_conf_path.read_text() == first


def test_uploaded_certificate_must_match_its_key(dns_settings, admin_client):
    from sandia.dns import certs
    from sandia.tls import ensure_self_signed_cert

    one = ensure_self_signed_cert(dns_settings.data_dir / "a")
    two = ensure_self_signed_cert(dns_settings.data_dir / "b")
    with pytest.raises(certs.CertError, match="does not belong"):
        certs.install_uploaded(dns_settings, one[0].read_bytes(), two[1].read_bytes())
    with pytest.raises(certs.CertError):
        certs.install_uploaded(dns_settings, b"junk", b"junk")
    cert_path, key_path = certs.install_uploaded(dns_settings, one[0].read_bytes(), one[1].read_bytes())
    assert certs.read_cert(cert_path).self_signed and key_path.exists()


def test_rule_test_box_reports_the_verdict(dns_settings, viewer_client):
    page = viewer_client.post("/dns/rules/test", data={"domain": "deep.tracker.example"})
    assert "Blocked" in page.text and "||tracker.example^" in page.text
    assert "no rule matches" in viewer_client.post("/dns/rules/test", data={"domain": "fine.example"}).text


def test_health_reports_only_what_it_observed(dns_settings, viewer_client):
    page = viewer_client.get("/dns/health").text
    assert "unbound is active" in page and "no errors" in page
    # No unbound-control in the test environment: said plainly, not guessed around.
    assert "statistics are unavailable" in page
    # The managed file has no DoT/DoH and a loopback-only allow list.
    assert "Open resolver" not in page and "Certificate" not in page


def test_health_flags_an_open_resolver_and_a_missing_certificate(dns_settings, viewer_client):
    config = DnsConfig(access=[("0.0.0.0/0", "allow")], log_queries=False, dot=True, tls_cert="/nonexistent/c.pem", tls_key="/nonexistent/k.pem")
    dns_settings.unbound_conf_path.write_text(render_dns_config(config))
    page = viewer_client.get("/dns/health").text
    assert "Open resolver" in page and "query logging is off" in page and "/nonexistent/c.pem cannot be read" in page



def test_two_upstream_fields_and_not_both(dns_settings, admin_client):
    page = admin_client.get("/dns/settings").text
    assert 'name="upstreams_plain"' in page and 'name="upstreams_encrypted"' in page and "Check servers" in page
    base = {"listen": "127.0.0.1", "access": "127.0.0.0/8 allow", "cache_min_ttl": "0", "cache_max_ttl": "86400", "msg_cache_size": "4m", "rrset_cache_size": "8m"}
    submit(admin_client, "/dns/settings", data={**base, "upstreams_plain": "9.9.9.9\n1.1.1.1"})
    assert [(u.address, u.tls_name) for u in _live(dns_settings).upstreams] == [("9.9.9.9", ""), ("1.1.1.1", "")]
    both = admin_client.post("/dns/settings", data={**base, "upstreams_plain": "9.9.9.9", "upstreams_encrypted": "1.1.1.1 cloudflare-dns.com"}, follow_redirects=True)
    assert "not both" in both.text
    assert [u.address for u in _live(dns_settings).upstreams] == ["9.9.9.9", "1.1.1.1"]


def test_check_button_reports_without_saving(dns_settings, operator_client, monkeypatch):
    from sandia.dns import upstreams

    async def fake_check(servers):
        return [upstreams.CheckResult(servers[0].address, False, True, "example.com: NOERROR, 1 answers", 12.0)]

    monkeypatch.setattr(upstreams, "check_upstreams", fake_check)
    before = dns_settings.unbound_conf_path.read_text()
    page = operator_client.post("/dns/upstreams/check", data={"upstreams_plain": "9.9.9.9", "upstreams_encrypted": ""}).text
    assert "9.9.9.9" in page and "reachable" in page and "12 ms" in page
    bad = operator_client.post("/dns/upstreams/check", data={"upstreams_plain": "not-an-ip", "upstreams_encrypted": "1.1.1.1 x.example"}).text
    assert "not both" in bad
    assert dns_settings.unbound_conf_path.read_text() == before


def test_viewer_cannot_run_the_check(dns_settings, viewer_client):
    assert viewer_client.post("/dns/upstreams/check", data={"upstreams_plain": "9.9.9.9"}).status_code == 403


def test_advanced_options_are_saved_only_when_they_differ(dns_settings, admin_client):
    form = {"listen": "127.0.0.1", "access": "127.0.0.0/8 allow", "cache_min_ttl": "0", "cache_max_ttl": "86400", "msg_cache_size": "4m", "rrset_cache_size": "8m"}
    submit(admin_client, "/dns/settings", data=form)
    assert "num-threads" not in dns_settings.unbound_conf_path.read_text()  # every default: nothing written
    # opt__do-ip6 and the other checkboxes are unticked, i.e. "no", unless sent.
    ticked = {f"opt__{key}": "on" for key in ("do-ip4", "do-udp", "do-tcp", "harden-glue", "harden-dnssec-stripped", "harden-below-nxdomain", "aggressive-nsec", "rrset-roundrobin", "minimal-responses", "do-not-query-localhost", "so-reuseport", "do-ip6")}
    submit(admin_client, "/dns/settings", data={**form, **ticked, "opt__num-threads": "4", "opt__private-address": "10.0.0.0/8\n192.168.0.0/16", "opt__serve-expired": "on"})
    live = _live(dns_settings)
    assert live.options == {"num-threads": ["4"], "private-address": ["10.0.0.0/8", "192.168.0.0/16"], "serve-expired": ["yes"]}
    bad = admin_client.post("/dns/settings", data={**form, **ticked, "opt__num-threads": "999"}, follow_redirects=True)
    assert "num-threads" in bad.text
    assert _live(dns_settings).options["num-threads"] == ["4"]


def _log_with_client(settings, tmp_path):
    log = tmp_path / "client.log"
    day = f"{datetime.now() - timedelta(days=2):%b %d}"
    log.write_text(
        f"{day} 04:04:39 host unbound[1]: [1:0] query: 192.168.1.50 nas.example. A IN\n"
        f"{day} 04:04:39 host unbound[1]: [1:0] reply: 192.168.1.50 nas.example. A IN NOERROR 0.01 0 50\n"
    )
    settings.dns_log_path = log


def test_query_log_shows_mac_and_vendor_and_searches_by_mac(dns_settings, viewer_client, tmp_path):
    _log_with_client(dns_settings, tmp_path)
    page = viewer_client.get("/dns/queries").text
    assert "00:11:22:33:44:55" in page and "MAC address" in page and "Vendor" in page
    assert "nas.example" in viewer_client.get("/dns/queries/table?q=00:11:22").text
    assert "nas.example" not in viewer_client.get("/dns/queries/table?q=aa:aa:aa").text


def test_clear_query_log_hides_what_was_logged(dns_settings, operator_client):
    assert "debian.org" in operator_client.get("/dns/queries/table").text
    response = operator_client.post("/dns/log/clear", follow_redirects=True)
    assert "Query log cleared" in response.text
    assert "debian.org" not in operator_client.get("/dns/queries/table").text
    assert "debian.org" not in operator_client.get("/dns").text


def test_viewer_cannot_clear_log_or_statistics(dns_settings, viewer_client):
    assert viewer_client.post("/dns/log/clear").status_code == 403
    assert viewer_client.post("/dns/stats/reset").status_code == 403


def test_reset_statistics_resets_counters_history_and_top_lists(dns_settings, operator_client, app, monkeypatch):
    from sandia.models import DnsStatSample
    from sandia.routers import dns as dns_router

    calls = []

    async def fake_control(settings, *args):
        calls.append(args)
        return ""

    monkeypatch.setattr(dns_router, "run_control", fake_control)
    with Session(app.state.engine) as session:
        session.add(DnsStatSample(ts=1, up=1, queries=5, cachehits=1, cachemiss=4, noerror=5, nxdomain=0, servfail=0, refused=0))
        session.commit()
    assert "Statistics reset" in operator_client.post("/dns/stats/reset", follow_redirects=True).text
    assert calls == [("stats",)]
    with Session(app.state.engine) as session:
        assert session.exec(select(DnsStatSample)).all() == []
    assert "debian.org" not in operator_client.get("/dns/queries/table").text


def test_failed_reset_says_why_and_keeps_the_log(dns_settings, operator_client):
    # No unbound-control here: the reset must not pretend to have worked.
    page = operator_client.post("/dns/stats/reset", follow_redirects=True).text
    assert "Reset failed" in page and "Statistics reset" not in page
    assert "debian.org" in operator_client.get("/dns/queries/table").text


def test_generated_certificate_is_p384_and_shown_with_its_key_to_admins_only(dns_settings, admin_client, app):
    response = admin_client.post("/dns/cert/generate", data={"names": "dns.example.lan, 192.168.1.2"}, follow_redirects=True)
    assert "New certificate created" in response.text
    cert_path, key_path = dns_settings.unbound_tls_dir / "sandia-dns.pem", dns_settings.unbound_tls_dir / "sandia-dns.key"
    from sandia.dns.certs import read_cert

    info = read_cert(cert_path)
    assert "secp384r1" in info.algorithm and "SHA384" in info.algorithm
    assert "dns.example.lan" in info.names and "192.168.1.2" in info.names
    admin_page = admin_client.get("/dns/settings").text
    assert "BEGIN CERTIFICATE" in admin_page and "BEGIN PRIVATE KEY" in admin_page
    assert key_path.read_text().strip().splitlines()[1] in admin_page
    viewer = make_client(app)
    login(viewer, "viewer", "viewer-pass-123")
    other = viewer.get("/dns/settings").text
    assert "BEGIN CERTIFICATE" in other and "BEGIN PRIVATE KEY" not in other
    first = cert_path.read_text()
    admin_client.post("/dns/cert/generate", data={"names": ""})
    assert cert_path.read_text() != first


def test_certificate_names_are_validated(dns_settings, admin_client):
    page = admin_client.post("/dns/cert/generate", data={"names": "bad name!"}, follow_redirects=True).text
    assert "Certificate not created" in page


def test_rewrite_form_takes_wildcards_and_detects_the_type(dns_settings, admin_client):
    submit(admin_client, "/dns/records", data={"name": "*.Example.lan", "type": "auto", "value": "192.168.1.9", "ttl": "60"})
    submit(admin_client, "/dns/records", data={"name": "*.v6.lan", "type": "auto", "value": "2001:db8::1", "ttl": "60"})
    submit(admin_client, "/dns/records", data={"name": "alias.lan", "type": "auto", "value": "nas.lan", "ttl": "60"})
    live = _live(dns_settings)
    assert [(r.name, r.type, r.ptr) for r in live.records] == [("*.example.lan", "A", False), ("*.v6.lan", "AAAA", False), ("alias.lan", "CNAME", False)]
    assert "DNS Rewrites" in admin_client.get("/dns/records").text



FILTER = """! Title: test
||ads.example^
||tracker.example^$important
@@||ok.ads.example^
0.0.0.0 hosts-blocked.example other-blocked.example
127.0.0.1 localhost
bare.example
||regexish.example^$dnstype=A
/ads[0-9]+/
##.banner
"""


@pytest.fixture
def list_source(dns_settings, tmp_path, monkeypatch):
    from sandia.dns import lists

    dns_settings.unbound_rpz_dir = tmp_path / "rpz"
    source = {"text": FILTER, "etag": "v1", "fail": None, "calls": 0}

    async def fake_fetch(url, etag):
        source["calls"] += 1
        if source["fail"]:
            raise lists.ListError(source["fail"])
        if etag and etag == source["etag"]:
            return None
        return source["text"], source["etag"]

    monkeypatch.setattr(lists, "_fetch", fake_fetch)
    return source


def _add_list(client, name="AdGuard DNS filter", url="https://lists.example/filter_1.txt"):
    return submit(client, "/dns/blocklists", data={"name": name, "url": url, "kind": "filter"})


def test_adding_an_adguard_list_converts_it_and_shows_it(dns_settings, admin_client, list_source):
    _add_list(admin_client)
    live = _live(dns_settings)
    assert [(b.name, b.managed) for b in live.blocklists] == [("adguard-dns-filter.rpz.sandia", True)]
    zone = (dns_settings.unbound_rpz_dir / "sandia-list-adguard-dns-filter.rpz").read_text()
    assert "ads.example CNAME ." in zone and "*.ads.example CNAME ." in zone
    assert "hosts-blocked.example CNAME ." in zone and "*.hosts-blocked.example" not in zone
    assert "ok.ads.example CNAME rpz-passthru." in zone
    assert "regexish" not in zone and "localhost CNAME" not in zone
    page = admin_client.get("/dns/blocklists").text
    assert "AdGuard DNS filter" in page and "https://lists.example/filter_1.txt" in page
    assert "lines skipped" in page and "exceptions" in page
    text = dns_settings.unbound_conf_path.read_text()
    assert 'zonefile: "/var/lib/unbound/sandia-list-adguard-dns-filter.rpz"' in text and "url:" not in text.split("rpz:")[1]


def test_a_list_that_cannot_be_downloaded_is_not_added(dns_settings, admin_client, list_source):
    list_source["fail"] = "the server answered HTTP 404"
    response = admin_client.post("/dns/blocklists", data={"name": "x", "url": "https://lists.example/x.txt", "kind": "filter"}, follow_redirects=True)
    assert "The list was not added" in response.text and "HTTP 404" in response.text
    assert _live(dns_settings).blocklists == []
    list_source["fail"] = None
    list_source["text"] = "this is not a filter list\n"
    response = admin_client.post("/dns/blocklists", data={"name": "x", "url": "https://lists.example/x.txt", "kind": "filter"}, follow_redirects=True)
    assert "no usable rules" in response.text


def test_check_for_updates_reports_unchanged_updated_and_failed(dns_settings, admin_client, list_source, monkeypatch):
    from sandia.dns import lists
    from sandia.routers import dns as dns_router

    reloaded = []

    async def fake_control(settings, *args):
        reloaded.append(args)
        return ""

    monkeypatch.setattr(lists, "run_control", fake_control)
    monkeypatch.setattr(dns_router, "run_control", fake_control)
    _add_list(admin_client)
    zone = "adguard-dns-filter.rpz.sandia"
    name = {"name": zone}
    assert "1 already current" in admin_client.post("/dns/blocklists/refresh", data=name, follow_redirects=True).text
    list_source["text"], list_source["etag"] = FILTER + "||new.example^\n", "v2"
    assert "1 updated" in admin_client.post("/dns/blocklists/refresh", data=name, follow_redirects=True).text
    assert ("auth_zone_reload", zone) in reloaded
    assert "new.example CNAME ." in (dns_settings.unbound_rpz_dir / "sandia-list-adguard-dns-filter.rpz").read_text()
    list_source["fail"] = "cannot download the list: timed out"
    page = admin_client.post("/dns/blocklists/refresh", data=name, follow_redirects=True).text
    assert "1 failed" in page and "timed out" in admin_client.get("/dns/blocklists").text
    list_source["fail"] = None
    list_source["etag"] = "v3"  # same content, new validator: still nothing to do
    assert "already current" in admin_client.post("/dns/blocklists/refresh", data={}, follow_redirects=True).text


def test_edit_renames_and_a_new_address_downloads_again(dns_settings, admin_client, list_source):
    _add_list(admin_client)
    zone = "adguard-dns-filter.rpz.sandia"
    page = admin_client.post("/dns/blocklists/edit", data={"name": zone, "title": "Renamed", "url": "https://lists.example/filter_1.txt"}, follow_redirects=True).text
    assert "Blocklist saved" in page and "Renamed" in admin_client.get("/dns/blocklists").text
    calls = list_source["calls"]
    list_source["text"] = "||other.example^\n"
    admin_client.post("/dns/blocklists/edit", data={"name": zone, "title": "Renamed", "url": "https://lists.example/filter_2.txt"}, follow_redirects=True)
    assert list_source["calls"] == calls + 1
    assert "other.example CNAME ." in (dns_settings.unbound_rpz_dir / "sandia-list-adguard-dns-filter.rpz").read_text()
    bad = admin_client.post("/dns/blocklists/edit", data={"name": zone, "title": "x", "url": "ftp://nope"}, follow_redirects=True).text
    assert "http://" in bad


def test_schedule_is_saved_and_viewers_cannot_change_lists(dns_settings, admin_client, list_source, app):
    from sandia.dns import lists

    assert "Every 12 hours" in admin_client.get("/dns/blocklists").text
    admin_client.post("/dns/blocklists/schedule", data={"schedule": "12h"})
    assert lists.load_state(dns_settings).schedule == "12h"
    assert admin_client.post("/dns/blocklists/schedule", data={"schedule": "yearly"}).status_code == 422
    viewer = make_client(app)
    login(viewer, "viewer", "viewer-pass-123")
    for path, data in (("/dns/blocklists/schedule", {"schedule": "off"}), ("/dns/blocklists/refresh", {}), ("/dns/blocklists/edit", {"name": "x", "url": "https://a.b/c"})):
        assert viewer.post(path, data=data).status_code == 403
    assert lists.load_state(dns_settings).schedule == "12h"


def test_a_list_can_be_disabled_and_enabled_again(dns_settings, admin_client, list_source):
    _add_list(admin_client)
    zone = "adguard-dns-filter.rpz.sandia"
    submit(admin_client, "/dns/blocklists/toggle", data={"name": zone})
    assert [(b.name, b.enabled) for b in _live(dns_settings).blocklists] == [(zone, False)]
    assert "rpz:" not in dns_settings.unbound_conf_path.read_text().split("# sandia:end")[1]
    page = admin_client.get("/dns/blocklists").text
    assert "Disabled" in page and "Enable" in page
    calls = list_source["calls"]
    assert "Checked 0 list(s)" in admin_client.post("/dns/blocklists/refresh", data={}, follow_redirects=True).text
    assert list_source["calls"] == calls  # a disabled list is not downloaded
    submit(admin_client, "/dns/blocklists/toggle", data={"name": zone})
    assert [(b.name, b.enabled) for b in _live(dns_settings).blocklists] == [(zone, True)]
    assert admin_client.post("/dns/blocklists/toggle", data={"name": "nope"}).status_code == 404


def test_a_fresh_install_offers_the_two_adguard_lists_switched_off(dns_settings, admin_client, list_source):
    dns_settings.unbound_conf_path.unlink()
    (dns_settings.data_dir / "dns-lists.json").unlink()
    page = admin_client.get("/dns/blocklists").text
    assert "filter_1.txt" in page and "filter_2.txt" in page and page.count("Disabled") == 2
    assert list_source["calls"] == 0  # nothing is downloaded until a list is enabled
    zone = "adguard-dns-filter.rpz.sandia"
    submit(admin_client, "/dns/blocklists/toggle", data={"name": zone})
    assert list_source["calls"] == 1 and [b.name for b in _live(dns_settings).blocklists if b.enabled] == [zone]


def test_retention_is_chosen_hides_old_queries_and_can_be_wiped(dns_settings, admin_client):
    from sandia.dns import retention

    assert retention.get(dns_settings) == 30
    assert 'name="days"' in admin_client.get("/dns/settings").text
    submit(admin_client, "/dns/retention", data={"days": "7"})
    assert retention.get(dns_settings) == 7
    assert admin_client.post("/dns/retention", data={"days": "5"}).status_code == 422
    # The fixture log is old, so a 24 hour window shows none of it.
    submit(admin_client, "/dns/retention", data={"days": "1"})
    assert "nas.lan" not in admin_client.get("/dns/queries").text
    response = admin_client.post("/dns/stats/reset", data={"back": "/dns/settings"})
    assert response.headers["location"] == "/dns/settings"
    assert admin_client.post("/dns/stats/reset", data={"back": "https://evil.example"}).headers["location"] == "/dns"


def test_the_vendor_registry_is_fetched_once_at_start_when_missing(app, settings, monkeypatch):
    from fastapi.testclient import TestClient

    from sandia import oui_cache

    started = []
    monkeypatch.setattr(oui_cache, "start_refresh", lambda data_dir: started.append(data_dir))
    with TestClient(app):
        pass
    assert started == [settings.data_dir]  # nothing cached in a fresh data directory
    page = make_client(app)
    login(page, "admin", "admin-pass-123")
    assert "short built-in list" in page.get("/leases").text and "short built-in list" in page.get("/devices").text


BASE_SETTINGS = {"listen": "127.0.0.1", "access": "127.0.0.0/8 allow", "cache_min_ttl": "0", "cache_max_ttl": "86400", "msg_cache_size": "4m", "rrset_cache_size": "8m"}


def test_encrypted_providers_are_toggles_that_add_their_servers(dns_settings, admin_client, monkeypatch):
    from sandia.dns import upstreams

    async def trust(text, reachable_only=False):  # no network in tests: take the "address name" lines as given
        return [upstreams.Upstream(*line.split()) for line in upstreams.split_lines(text)]

    monkeypatch.setattr(upstreams, "parse_encrypted", trust)
    submit(admin_client, "/dns/settings", data={**BASE_SETTINGS, "provider": ["cloudflare", "google"], "upstreams_encrypted": "9.9.9.9 dns.quad9.net"})
    saved = sorted((u.address, u.tls_name) for u in _live(dns_settings).upstreams)
    assert saved == sorted([("1.1.1.1", "cloudflare-dns.com"), ("1.0.0.1", "cloudflare-dns.com"), ("8.8.8.8", "dns.google"), ("8.8.4.4", "dns.google"), ("9.9.9.9", "dns.quad9.net")])
    page = admin_client.get("/dns/settings").text
    assert page.count('name="provider"') == 3 and page.count('name="provider" value="cloudflare" class="peer sr-only" checked') == 1
    assert "9.9.9.9 dns.quad9.net" in page and "1.1.1.1 cloudflare-dns.com</textarea>" not in page  # typed line stays, provider lines do not
    submit(admin_client, "/dns/settings", data={**BASE_SETTINGS, "provider": ["quad9"]})
    assert sorted(u.address for u in _live(dns_settings).upstreams) == ["149.112.112.112", "9.9.9.9"]


def test_upstream_selection_mode_sets_the_fastest_server_share(dns_settings, admin_client):
    submit(admin_client, "/dns/settings", data={**BASE_SETTINGS, "upstream_mode": "fastest"})
    assert _live(dns_settings).options["fast-server-permil"] == ["900"]
    assert "fast-server-permil: 900" in dns_settings.unbound_conf_path.read_text()
    assert '<option value="fastest" selected' in admin_client.get("/dns/settings").text
    submit(admin_client, "/dns/settings", data={**BASE_SETTINGS, "upstream_mode": "spread"})
    assert "fast-server-permil" not in dns_settings.unbound_conf_path.read_text()


def test_a_made_up_mac_is_labelled_private_and_a_real_one_is_not():
    from sandia.vendors import lookup_vendor

    assert lookup_vendor("12:1b:55:f2:25:bc") == "Private (randomized MAC)"  # locally administered bit set
    assert lookup_vendor("ac:de:48:11:22:33") == "Apple"  # a registered vendor wins
    assert lookup_vendor("ff:ff:ff:ff:ff:ff") is None  # broadcast is not a device address
    assert lookup_vendor("00:00:5e:00:00:01") != "Private (randomized MAC)"  # globally administered


def test_lease_sync_makes_a_restricted_key_and_refuses_bad_input(dns_settings, admin_client, operator_client):
    import stat

    from sandia.dns import leasesync

    assert operator_client.get("/dns/integrations").status_code == 403  # keys and outbound ssh are admin only
    admin = make_client(admin_client.app)
    login(admin, "admin", "admin-pass-123")
    admin.post("/dns/integrations/key")
    key_file = dns_settings.data_dir / "lease-sync" / "id_ed25519"
    assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
    import html

    page = html.unescape(admin.get("/dns/integrations").text)
    assert "echo 'restrict,command=\"cat /var/lib/kea/kea-leases4.csv\" ssh-ed25519 " in page and "authorized_keys" in page and "PRIVATE KEY" not in page
    assert "refused the key" in leasesync.hint("root@h: Permission denied (publickey).") and leasesync.hint("something unknown") == ""
    for host, user, path in [("-oProxyCommand=x", "root", "/var/lib/kea/kea-leases4.csv"), ("h", "root", "/etc/../shadow"), ("h", "a b", "/x"), ("h", "root", "/x;reboot")]:
        admin.post("/dns/integrations", data={"host": host, "port": "22", "ssh_user": user, "path": path, "schedule": "off"})
        assert leasesync.load(dns_settings).host == ""


def test_lease_sync_copy_supplies_the_mac_for_the_query_log(dns_settings, admin_client, tmp_path, monkeypatch):
    from sandia.dns import leasesync

    csv_text = "address,hwaddr,client_id,valid_lifetime,expire,subnet_id,fqdn_fwd,fqdn_rev,hostname,state,user_context,pool_id\n192.168.1.77,3c:22:fb:12:34:56,,3600,4102444800,1,0,0,nas,0,,0\n"

    async def fake_ssh(settings, config):
        return csv_text

    monkeypatch.setattr(leasesync, "_ssh", fake_ssh)
    _log_with_client(dns_settings, tmp_path)
    dns_settings.dns_log_path.write_text(dns_settings.dns_log_path.read_text().replace("192.168.1.50", "192.168.1.77"))  # a client no local lease knows
    admin = make_client(admin_client.app)
    login(admin, "admin", "admin-pass-123")
    admin.post("/dns/integrations", data={"host": "192.168.1.2", "port": "22", "ssh_user": "root", "path": "/var/lib/kea/kea-leases4.csv", "schedule": "hourly"})
    assert "Fetched 1 leases" in admin.post("/dns/integrations/fetch", follow_redirects=True).text
    page = admin.get("/dns/queries").text
    assert "3c:22:fb:12:34:56" in page


def test_query_log_filters_by_vendor_client_and_answer_from_what_the_log_holds(dns_settings, viewer_client, tmp_path):
    from sandia.dns.querylog import filter_queries, load_dns_queries
    from sandia.vendors import lookup_vendor

    _log_with_client(dns_settings, tmp_path)
    queries, _unavailable = load_dns_queries(dns_settings)
    macs = {"192.168.1.50": "ac:de:48:11:22:33"}  # Apple
    pick = lambda **kw: [q.name for q in filter_queries(queries, macs=macs, vendor_of=lookup_vendor, **kw)]
    assert pick(text="apple") == ["nas.example"] and pick(text="samsung") == []  # the search covers the vendor
    assert pick(vendor="Apple") == ["nas.example"] and pick(vendor="-") == []
    assert pick(client="192.168.1.50") == ["nas.example"] and pick(client="10.9.9.9") == []
    assert pick(status="noerror") == ["nas.example"] and pick(status="nxdomain") == []
    page = viewer_client.get("/dns/queries").text
    assert 'name="client"' in page and 'name="vendor"' in page and "192.168.1.50" in page and "All vendors" in page


def test_an_existing_install_is_offered_the_two_adguard_lists_switched_off_until_removed(dns_settings, admin_client, list_source):
    save_state(dns_settings, ListState())  # an install from before the default lists existed: none dismissed
    page = admin_client.get("/dns/blocklists").text
    assert "filter_1.txt" in page and "filter_2.txt" in page and page.count("Disabled") == 2
    assert page.count('role="switch"') == 2 and 'aria-checked="false"' in page and list_source["calls"] == 0
    first = "adguard-dns-filter.rpz.sandia"
    submit(admin_client, "/dns/blocklists/toggle", data={"name": first})  # switching one on downloads it first
    assert sorted((b.name, b.enabled) for b in _live(dns_settings).blocklists) == [("adaway-default-blocklist.rpz.sandia", False), (first, True)]
    assert list_source["calls"] == 1
    submit(admin_client, "/dns/blocklists/delete", data={"name": "adaway-default-blocklist.rpz.sandia"})
    assert [b.name for b in _live(dns_settings).blocklists] == [first]
    assert "filter_2.txt" not in admin_client.get("/dns/blocklists").text  # removed means removed


def test_a_reservation_supplies_the_mac_and_vendor_for_a_client_without_a_lease(dns_settings, viewer_client, tmp_path):
    _log_with_client(dns_settings, tmp_path)
    dns_settings.dns_log_path.write_text(dns_settings.dns_log_path.read_text().replace("192.168.1.50", "192.168.1.88"))  # no lease for it
    dns_settings.dhcpd_conf_path.write_text(
        "subnet 192.168.1.0 netmask 255.255.255.0 { range 192.168.1.100 192.168.1.150; }\n"
        "host printer { hardware ethernet ac:de:48:12:34:99; fixed-address 192.168.1.88; }\n"
        "host by-name { hardware ethernet aa:bb:cc:00:00:01; fixed-address printer.example; }\n"
    )
    page = viewer_client.get("/dns/queries").text
    assert "ac:de:48:12:34:99" in page and "Apple" in page
    assert "aa:bb:cc:00:00:01" not in page  # a host name is not an address to match
