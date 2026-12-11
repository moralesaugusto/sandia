from pathlib import Path

from sqlmodel import Session, SQLModel, create_engine, select

from sandia.dns.querylog import filter_queries, parse_query_log
from sandia.dns.stats import history, parse_stats, record_sample, summarize
from sandia.models import DnsStatSample

FIXTURES = Path(__file__).parent / "fixtures"


def test_real_unbound_log_is_parsed_with_blocks_from_local_actions_only():
    queries = parse_query_log((FIXTURES / "sample_unbound.log").read_text())
    assert len(queries) == 10
    by_name = {(q.name, q.qtype): q for q in queries}
    blocked = by_name[("ads.example", "A")]
    assert (blocked.blocked_by, blocked.action, blocked.rcode, blocked.client) == ("ads.example", "always_nxdomain", "NXDOMAIN", "127.0.0.1")
    # A static local zone answers but does not block, and an upstream
    # NXDOMAIN is just an answer.
    assert by_name[("nas.lan.test", "A")].blocked_by is None
    assert by_name[("nonexistent-zz.debian.org", "A")].blocked_by is None
    assert by_name[("nonexistent-zz.debian.org", "A")].rcode == "NXDOMAIN"
    assert by_name[("debian.org", "A")].cached is False and by_name[("debian.org", "A")].seconds > 0.1


def test_log_file_format_and_filters():
    text = (
        "[1796961880] unbound[10:0] query: 10.0.0.5 Example.COM. A IN\n"
        "[1796961880] unbound[10:0] reply: 10.0.0.5 Example.COM. A IN NOERROR 0.01 0 50\n"
        "[1796961881] unbound[10:0] info: ads.example. always_nxdomain 10.0.0.6@5000 ads.example. A IN\n"
        "[1796961881] unbound[10:0] reply: 10.0.0.6 ads.example. A IN NXDOMAIN 0.0 0 40\n"
        "garbage line\n"
    )
    queries = parse_query_log(text)
    assert [q.name for q in queries] == ["example.com", "ads.example"]
    assert queries[1].blocked_by == "ads.example"
    assert [q.name for q in filter_queries(queries, status="blocked")] == ["ads.example"]
    assert [q.name for q in filter_queries(queries, text="10.0.0.5")] == ["example.com"]
    assert [q.name for q in filter_queries(queries)] == ["ads.example", "example.com"]  # newest first


def test_blocklist_hits_come_from_rpz_log_lines_and_passthru_is_not_a_block():
    # Captured from Unbound 1.26.2 with an rpz clause (rpz-log-name "mylist").
    queries = {q.name: q for q in parse_query_log((FIXTURES / "sample_unbound_rpz.log").read_text())}
    assert queries["bad.example.com"].blocked_by == "rpz:mylist"
    assert queries["bad.example.com"].action == "rpz-nxdomain"
    assert queries["sub.bad.example.com"].blocked_by == "rpz:mylist"
    # passthru lets the query through, so it is not a block.
    assert queries["allow.example.com"].blocked_by is None
    assert queries["allow.example.com"].rcode == "NOERROR"


def test_stats_summary_from_real_counters():
    summary = summarize(parse_stats((FIXTURES / "sample_unbound_stats.txt").read_text()))
    assert (summary.queries, summary.cache_hits, summary.cache_misses) == (10, 4, 6)
    assert summary.hit_ratio == 0.4
    assert summary.rcodes == {"NOERROR": 6, "NXDOMAIN": 4}
    assert summary.qtypes == {"A": 5, "AAAA": 5}
    assert summary.extended


def test_history_uses_deltas_and_handles_an_unbound_restart():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    base = 1_800_000_000
    with Session(engine) as session:
        for offset, up, queries in [(0, 100, 100), (60, 160, 130), (120, 220, 190), (180, 10, 20)]:
            record_sample(session, {"time.up": up, "total.num.queries": queries}, now=base + offset)
        series = history(session, since=base - 60, buckets=4)
    # 30 + 60 over the first two intervals, then a restart: the new counter is all new traffic.
    assert sum(bucket["queries"] for bucket in series) == 30 + 60 + 20


def test_old_samples_are_pruned_by_the_chosen_retention():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    now = 10_000_000
    with Session(engine) as session:
        record_sample(session, {"time.up": 1, "total.num.queries": 1}, now=now - 8 * 86400, keep_days=90)
        record_sample(session, {"time.up": 2, "total.num.queries": 2}, now=now - 3600, keep_days=7)
        assert [s.up for s in session.exec(select(DnsStatSample))] == [2]


def test_dump_infra_gives_the_forwarders_round_trip_and_ignores_other_zones():
    from sandia.dns import speed

    text = (
        "1.1.1.1@853 . ttl 899 ping 9 var 6 rtt 31 rto 55 tA 0 tAAAA 0 tother 0\n"
        "9.9.9.9@853 . ttl 899 ping 14 var 9 rtt 52 rto 88 tA 0\n"
        "192.5.5.241 debian.org. ttl 300 ping 3 var 2 rtt 40 rto 40 tA 0\n"  # an authoritative server, not an upstream
        "broken line\n"
    )
    assert speed.parse_infra(text) == {"1.1.1.1@853": 31, "9.9.9.9@853": 52}
    assert speed.label("1.1.1.1@853") == "Cloudflare" and speed.label("10.0.0.1") == ""


def test_upstream_speed_averages_come_from_samples_and_a_timeout_is_not_sampled():
    from sandia.dns import speed
    from sandia.models import DnsUpstreamSample

    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        for ts, rtt in ((1000, 30), (1060, 50), (1120, speed.TIMEOUT_MS)):
            speed.record_speeds(session, {"1.1.1.1@853": rtt}, ts, keep_days=30)
        assert [s.rtt_ms for s in session.exec(select(DnsUpstreamSample))] == [30, 50]
        rows = speed.rows(session, {"1.1.1.1@853": 40, "9.9.9.9@853": 70}, since=900)
        assert [(r.server, r.rtt_ms, r.average_ms, r.samples) for r in rows] == [("1.1.1.1@853", 40, 40.0, 2), ("9.9.9.9@853", 70, None, 0)]
        speed.record_speeds(session, {"1.1.1.1@853": 20}, 1000 + 31 * 86400, keep_days=30)  # the old readings age out
        assert [s.rtt_ms for s in session.exec(select(DnsUpstreamSample))] == [20]


def test_answer_times_leave_out_blocked_answers_and_split_cached():
    from sandia.dns.querylog import DnsQuery
    from sandia.dns.speed import answer_times

    def query(seconds, cached=False, blocked=None, epoch=5000):
        return DnsQuery("", "c", "n", "A", "NOERROR", cached, seconds, blocked, None, epoch)

    times = answer_times([query(0.100), query(0.300), query(0.0, cached=True), query(0.0, blocked="ads"), query(9.0, epoch=1)], since=4000)
    assert times.count == 3 and round(times.average_ms) == 133 and round(times.p95_ms) == 300
    assert times.cached_ms == 0 and round(times.uncached_ms) == 200
    assert answer_times([], since=0) is None


def test_log_history_and_counter_history_split_the_same_way_into_coloured_parts(monkeypatch):
    import time as time_module

    from sandia.dns.querylog import DnsQuery
    from sandia.dns.stats import SEGMENTS, log_history

    monkeypatch.setattr(time_module, "time", lambda: 10_000.0)
    since = 10_000.0 - 3600

    def query(epoch, rcode="NOERROR", cached=False, blocked=None):
        return DnsQuery("", "c", "n", "A", rcode, cached, 0.01, blocked, None, epoch)

    series = log_history([query(since + 5), query(since + 6, cached=True), query(since + 7, "NXDOMAIN"), query(since + 8, blocked="ads", rcode="NXDOMAIN"), query(since + 9, "SERVFAIL"), query(since - 1)], since)
    first = series[0]
    assert {part: first[part] for part in SEGMENTS} == {"allowed": 1, "cached": 1, "nxdomain": 1, "blocked": 1, "failed": 1} and first["queries"] == 5
    assert len(series) == 60 and sum(b["queries"] for b in series) == 5  # the query before the hour is not counted

    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        for ts, up, q, hits, nx, blocked in ((9000, 100, 0, 0, 0, 0), (9060, 160, 10, 4, 4, 3)):
            session.add(DnsStatSample(ts=ts, up=up, queries=q, cachehits=hits, cachemiss=q - hits, noerror=q - nx, nxdomain=nx, servfail=0, refused=0, blocked=blocked))
        session.commit()
        total = {part: sum(b[part] for b in history(session, since)) for part in SEGMENTS}
    # 10 queries: 3 blocked (their NXDOMAIN is not counted twice), 1 plain NXDOMAIN, 4 from the cache, 2 resolved.
    assert total == {"allowed": 2, "cached": 4, "nxdomain": 1, "blocked": 3, "failed": 0}


def test_record_sample_counts_blocklist_actions_as_blocked():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        record_sample(session, {"total.num.queries": 9, "num.rpz.action.rpz-nxdomain": 4, "num.rpz.action.rpz-drop": 1}, now=1000)
        assert session.exec(select(DnsStatSample)).one().blocked == 5


def _q(client, name, rcode="NOERROR", blocked=None, epoch=10_000):
    from sandia.dns.querylog import DnsQuery

    return DnsQuery("", client, name, "A", rcode, False, 0.01, blocked, None, epoch)


def test_dns_wall_of_shame_rankings_are_plain_counts():
    from sandia.dns import shame

    queries = (
        [_q("10.0.0.1", f"ads{n}.example", "NXDOMAIN", blocked="list") for n in range(5)]  # 5 blocked of 6
        + [_q("10.0.0.1", "ok.example")]
        + [_q("10.0.0.2", "tv.example") for _ in range(8)]  # 8 asks of the same name
        + [_q("10.0.0.2", "gone.example", "NXDOMAIN") for _ in range(2)]
        + [_q("10.0.0.3", "x.example", "SERVFAIL"), _q("10.0.0.3", "y.example", "REFUSED"), _q("10.0.0.3", "z.example")]
    )
    blocked = shame.top_blocked_clients(queries)
    assert [(r.client, r.count, r.queries, round(r.share, 2)) for r in blocked] == [("10.0.0.1", 5, 6, 0.83)]  # a client with nothing blocked is not listed
    chatty = shame.top_chatty_clients(queries)
    assert [(r.client, r.count) for r in chatty] == [("10.0.0.2", 10), ("10.0.0.1", 6), ("10.0.0.3", 3)] and round(chatty[0].share, 2) == 0.53  # 10 of 19
    repeaters = shame.top_repeaters(queries)
    assert [(r.client, r.name, r.count, r.blocked) for r in repeaters] == [("10.0.0.2", "tv.example", 8, False)]  # twice is not a pattern
    failures = shame.top_failure_clients(queries)
    # Blocked answers that came back as NXDOMAIN are not failures.
    assert [(r.client, r.count, r.nxdomain, r.servfail, r.refused) for r in failures] == [("10.0.0.3", 2, 0, 1, 1), ("10.0.0.2", 2, 2, 0, 0)]  # equal counts: the one with the higher share of its own queries first
    assert "10.0.0.1" not in [r.client for r in failures]


def test_dns_wall_of_shame_windows_cut_by_age():
    from sandia.dns import shame

    old, new = _q("10.0.0.1", "a.example", epoch=1_000), _q("10.0.0.1", "b.example", epoch=100_000)
    assert shame.in_window([old, new], "all", 100_100) == [old, new]
    assert shame.in_window([old, new], "24h", 100_100) == [new]
    assert shame.in_window([old, new], "7d", 100_100) == [old, new]  # 99,100 seconds old is inside 7 days
