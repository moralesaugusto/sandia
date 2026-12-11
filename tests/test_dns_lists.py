
from sandia.dns import lists
from sandia.dns.adguard import build_zone, parse_list
from sandia.dns.config_file import parse_dns_config, render_dns_config
from sandia.dns.model import DEFAULT_LISTS, Blocklist, DnsConfig


def test_parse_reads_adguard_and_hosts_lines_and_counts_the_rest():
    parsed = parse_list(
        "! comment\n# comment\n[Adblock Plus 2.0]\n"
        "||Ads.Example.com^\n||x.example^$important\n@@||ok.example^\n"
        "0.0.0.0 a.example b.example # trailing\n::1 localhost\n127.0.0.1 localhost.localdomain\n"
        "bare.example\n"
        "||dnstype.example^$dnstype=AAAA\n||wild*.example^\n|exact.example^\n/re[0-9]/\n##.ad\nexample.com/path\n"
    )
    assert parsed.block_subtree == {"ads.example.com", "x.example"}
    assert parsed.allow_subtree == {"ok.example"}
    assert parsed.block_exact == {"a.example", "b.example", "bare.example"}
    assert parsed.skipped == 5  # "##.ad" is read as a comment


def test_zone_skips_covered_names_and_keeps_only_exceptions_that_override():
    parsed = parse_list(
        "||ads.example^\nsub.ads.example\n0.0.0.0 hosts.example\n||hosts.example^\n"
        "@@||ok.ads.example^\n@@||unrelated.example^\n@@||example^\n"
    )
    zone = build_zone("t.rpz.sandia", parsed, 1)
    lines = zone.text.splitlines()
    assert lines[0] == "$ORIGIN t.rpz.sandia."
    assert "ads.example CNAME ." in lines and "*.ads.example CNAME ." in lines
    assert "sub.ads.example CNAME ." not in lines  # already under ||ads.example^
    assert lines.count("hosts.example CNAME .") == 1 and "*.hosts.example CNAME ." in lines
    assert "ok.ads.example CNAME rpz-passthru." in lines and "*.ok.ads.example CNAME rpz-passthru." in lines
    assert not any("unrelated.example" in line for line in lines)  # nothing to override
    assert (zone.rules, zone.exceptions) == (2, 1)


def test_managed_list_round_trips_through_the_config_file():
    config = DnsConfig(blocklists=[Blocklist("ads.rpz.sandia", "", managed=True), Blocklist("rpz.example.org", "https://example.org/x.rpz")])
    text = render_dns_config(config)
    assert 'zonefile: "/var/lib/unbound/sandia-list-ads.rpz"' in text and 'rpz-log-name: "ads"' in text
    assert parse_dns_config(text).blocklists == config.blocklists


def test_due_follows_the_schedule():
    state = lists.ListState("6h", {"a": lists.ListInfo("a", "u", checked=1000), "b": lists.ListInfo("b", "u", checked=1000 + 7 * 3600)})
    now = 1000 + 7 * 3600
    assert lists.due(state, {"a", "b", "gone"}, now) == ["a"]
    state.schedule = "off"
    assert lists.due(state, {"a"}, now) == []


def test_remove_unused_forgets_lists_and_their_zone_files(settings, tmp_path):
    settings.unbound_rpz_dir = tmp_path / "rpz"
    settings.unbound_rpz_dir.mkdir()
    state = lists.ListState("off", {"keep": lists.ListInfo("keep", "u"), "drop": lists.ListInfo("drop", "u")}, list(DEFAULT_LISTS))
    lists.save_state(settings, state)
    for slug in ("keep", "drop"):
        lists.zone_path(settings, slug).write_text("x")
    (settings.unbound_rpz_dir / "other.conf").write_text("not ours")
    lists.remove_unused(settings, {"keep"})
    assert set(lists.load_state(settings).lists) == {"keep"}
    assert lists.zone_path(settings, "keep").exists() and not lists.zone_path(settings, "drop").exists()
    assert (settings.unbound_rpz_dir / "other.conf").exists()


def test_slugs_are_unique_and_plain():
    assert lists.slugify("AdGuard DNS filter!", set()) == "adguard-dns-filter"
    assert lists.slugify("AdGuard DNS filter", {"adguard-dns-filter"}) == "adguard-dns-filter-2"
    assert lists.slugify("???", set()) == "list"


def test_disabled_lists_are_remembered_but_not_given_to_unbound():
    config = DnsConfig(
        blocklists=[
            Blocklist("ads.rpz.sandia", "", managed=True, enabled=False),
            Blocklist("rpz.example.org", "https://example.org/x.rpz", enabled=False),
            Blocklist("on.rpz.sandia", "", managed=True),
        ]
    )
    text = render_dns_config(config)
    assert text.count("\nrpz:") == 1 and 'name: "on.rpz.sandia"' in text and "ads.rpz.sandia\"" not in text
    assert "# blocklist-off: ads.rpz.sandia -" in text and "# blocklist-off: rpz.example.org https://example.org/x.rpz" in text
    assert sorted(parse_dns_config(text).blocklists, key=lambda b: b.name) == sorted(config.blocklists, key=lambda b: b.name)
    assert "module-config" not in render_dns_config(DnsConfig(blocklists=[Blocklist("a.rpz.sandia", "", managed=True, enabled=False)]))
