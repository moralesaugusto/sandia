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
