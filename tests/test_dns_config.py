import pytest

from sandia.dhcpd.parser import ParseError
from sandia.dns import rules
from sandia.dns.config_file import needs_restart, parse_dns_config, render_dns_config
from sandia.dns.model import Blocklist, DnsConfig, Record, Upstream


def _full() -> DnsConfig:
    return DnsConfig(
        listen=["0.0.0.0", "::"],
        access=[("192.168.0.0/16", "allow"), ("127.0.0.0/8", "allow")],
        upstreams=[Upstream("1.1.1.1", "cloudflare-dns.com"), Upstream("9.9.9.9", "dns.quad9.net")],
        dot=True,
        doh=True,
        tls_cert="/etc/unbound/sandia-dns.pem",
        tls_key="/etc/unbound/sandia-dns.key",
        rules=["||ads.example^", "@@||ok.ads.example^", "||x.example^$dnsrewrite=192.0.2.1", "10.0.0.9 nas.lan"],
        records=[Record("nas.lan.test", "A", "192.168.1.50", 300, True), Record("alias.lan", "CNAME", "nas.lan.test", 60)],
        blocklists=[Blocklist("ads", "https://example.org/ads.rpz")],
        extra_server=["so-rcvbuf: 1m", "# kept note"],
        options={"do-ip6": ["no"], "private-address": ["10.0.0.0/8", "192.168.0.0/16"]},
        extra_clauses='stub-zone:\n  name: "x."\n  stub-addr: 10.0.0.1',
    )


def test_render_then_parse_gives_the_same_model_and_text():
    config = _full()
    text = render_dns_config(config)
    assert parse_dns_config(text) == config
    assert render_dns_config(parse_dns_config(text)) == text


def test_rendered_file_has_what_unbound_needs():
    text = render_dns_config(_full())
    assert "  interface: 0.0.0.0@853" in text and "  interface: ::@443" in text
    assert "  tls-port: 853" in text and "  https-port: 443" in text and '  http-endpoint: "/dns-query"' in text
    assert "  forward-addr: 1.1.1.1@853#cloudflare-dns.com" in text and "  forward-tls-upstream: yes" in text
    # Unbound answers SERVFAIL for every query if it cannot verify the upstream's certificate.
    assert '  tls-cert-bundle: "/etc/ssl/certs/ca-certificates.crt"' in text
    assert "tls-cert-bundle" not in render_dns_config(DnsConfig(upstreams=[Upstream("9.9.9.9")]))
    assert '  module-config: "respip validator iterator"' in text
    assert '  local-zone: "ads.example." always_nxdomain' in text
    assert '  local-zone: "ok.ads.example." transparent' in text
    assert '  local-data: "alias.lan. 60 IN CNAME nas.lan.test."' in text
    assert '  local-data-ptr: "192.168.1.50 nas.lan.test"' in text
    assert "  log-replies: yes" in text and "  extended-statistics: yes" in text


def test_hand_written_settings_survive_a_round_trip():
    text = "server:\n  so-rcvbuf: 1m\n  num-threads: 4\n  interface: 127.0.0.1\n  prefetch: no\n\nview:\n  name: v\n"
    config = parse_dns_config(text)
    assert config.extra_server == ["so-rcvbuf: 1m"]
    assert config.options == {"num-threads": ["4"]}
    assert config.prefetch is False
    again = render_dns_config(config)
    assert "  so-rcvbuf: 1m" in again and "  num-threads: 4" in again and "view:\n  name: v" in again


@pytest.mark.parametrize(
    "change, message",
    [
        (lambda c: setattr(c, "block_mode", "drop"), "block mode"),
        (lambda c: setattr(c, "listen", ["not-an-ip"]), "listen address"),
        (lambda c: setattr(c, "access", [("10.0.0.0/8", "yolo")]), "access action"),
        (lambda c: setattr(c, "upstreams", [Upstream("1.1.1.1", "a.example"), Upstream("9.9.9.9")]), "all DNS-over-TLS"),
        (lambda c: setattr(c, "dot", True), "certificate and key"),
        (lambda c: setattr(c, "msg_cache_size", '4m"; evil'), "cache sizes"),
        (lambda c: setattr(c, "rules", ["||*.example^"]), "plain domain"),
        (lambda c: setattr(c, "records", [Record("a.example", "A", "not-an-ip")]), "valid A address"),
        (lambda c: setattr(c, "records", [Record('a".example', "A", "10.0.0.1")]), "plain domain"),
        (lambda c: setattr(c, "blocklists", [Blocklist("x.example", 'https://e/"\nserver:')]), "http"),
    ],
)
def test_invalid_values_are_rejected_before_anything_is_written(change, message):
    config = DnsConfig()
    change(config)
    with pytest.raises(ValueError, match=message):
        render_dns_config(config)


def test_unreadable_server_line_is_reported():
    with pytest.raises(ParseError):
        parse_dns_config("server:\n  this is not a setting\n")


def test_restart_unless_the_change_is_known_to_apply_on_reload():
    base = render_dns_config(DnsConfig(upstreams=[Upstream("9.9.9.9")]))
    reloadable = render_dns_config(
        DnsConfig(upstreams=[Upstream("8.8.8.8")], rules=["||a.example^"], services={"tiktok": ["tiktok.com"]}, records=[Record("a.lan", "A", "10.0.0.1")], block_mode="refuse")
    )
    assert not needs_restart(base, reloadable)
    for changed in [
        DnsConfig(upstreams=[Upstream("9.9.9.9")], msg_cache_size="16m"),
        DnsConfig(upstreams=[Upstream("9.9.9.9")], listen=["0.0.0.0"]),
        DnsConfig(upstreams=[Upstream("9.9.9.9", "dns.quad9.net")]),  # a new CA bundle is only read at start-up
        DnsConfig(upstreams=[Upstream("9.9.9.9")], blocklists=[Blocklist("x", "https://e.org/x.rpz")]),
        DnsConfig(upstreams=[Upstream("9.9.9.9")], log_queries=False),
    ]:
        assert needs_restart(base, render_dns_config(changed))
    assert needs_restart("", base)


def test_rules_become_unbound_lines_with_allow_winning():
    lines = rules.unbound_lines(["||a.example^", "@@||a.example^", "! comment", "0.0.0.0 b.example", "10.1.1.1 c.example"], "refuse")
    assert lines == [
        'local-zone: "a.example." transparent',
        'local-zone: "b.example." always_refuse',
        'local-data: "c.example. 300 IN A 10.1.1.1"',
    ]


@pytest.mark.parametrize("line", ["example.com", "||example.com^$important", "/ads?/", "||*.example.com^", "@@10.0.0.1 a.example", "||exa mple.com^"])
def test_unsupported_rule_syntax_is_rejected_not_ignored(line):
    with pytest.raises(rules.RuleError):
        rules.parse_rule(line)


def test_evaluate_uses_the_most_specific_zone():
    lines = ["||tracker.example^", "@@||ok.tracker.example^", "||old.example^$dnsrewrite=10.0.0.5"]
    assert rules.evaluate("a.tracker.example", lines).action == "blocked"
    assert rules.evaluate("ok.tracker.example", lines).action == "allowed"
    assert rules.evaluate("x.ok.tracker.example", lines).action == "allowed"
    assert rules.evaluate("old.example", lines).action == "rewritten"
    assert rules.evaluate("fine.example", lines).action == "none"
    assert rules.evaluate("a.tracker.example", lines).rule == "||tracker.example^"


@pytest.mark.parametrize(
    ("key", "values"),
    [("num-threads", ["0"]), ("do-ip4", ["maybe"]), ("private-address", ["not-a-network"]), ("domain-insecure", ["Bad.Example."]), ("serve-expired-ttl", ["-1"])],
)
def test_option_values_are_checked(key, values):
    with pytest.raises(ValueError, match=key):
        render_dns_config(DnsConfig(options={key: values}))


def test_unknown_option_is_refused():
    with pytest.raises(ValueError, match="unknown option"):
        render_dns_config(DnsConfig(options={"no-such-option": ["1"]}))


def test_wildcard_rewrite_becomes_a_redirect_zone_and_round_trips():
    config = DnsConfig(records=[Record("*.example.lan", "A", "192.168.1.9", 60), Record("*.example.lan", "AAAA", "2001:db8::9"), Record("www.other.lan", "CNAME", "host.other.lan")])
    text = render_dns_config(config)
    assert text.count('local-zone: "example.lan." redirect') == 1
    assert '"example.lan. 60 IN A 192.168.1.9"' in text and '"example.lan. 300 IN AAAA 2001:db8::9"' in text
    assert '"www.other.lan. 300 IN CNAME host.other.lan."' in text
    assert parse_dns_config(text).records == config.records


@pytest.mark.parametrize(
    ("records", "rules", "message"),
    [
        ([Record("*.example.lan", "A", "10.0.0.1", ptr=True)], [], "no reverse"),
        ([Record("*.example.lan", "A", "10.0.0.1"), Record("nas.example.lan", "A", "10.0.0.2")], [], "lies under the wildcard"),
        ([Record("*.example.lan", "A", "10.0.0.1")], ["||example.lan^"], "already covers"),
        ([Record("*.bad name", "A", "10.0.0.1")], [], "bad name"),
    ],
)
def test_wildcard_rewrite_conflicts_are_refused(records, rules, message):
    with pytest.raises(ValueError, match=message):
        render_dns_config(DnsConfig(records=records, rules=rules))
