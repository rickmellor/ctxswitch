"""The ledger's ``parent_host``: where the launcher ran, so a job launched over ssh nests under the right host."""
from datetime import datetime, timedelta, timezone

from test_usage_jobs import iso, ledger

from ctxswitch.collector.indexer import Indexer
from ctxswitch.collector.jobs import Jobs
from ctxswitch.collector.state import CollectorState
from ctxswitch.common.config import CollectorConfig

T0 = datetime(2026, 10, 30, 0, 0, 0, tzinfo=timezone.utc)
START = {"event": "start", "job": "J1", "sid": "S1", "session": "P",
         "workdir": "/home/rick/repos/demo", "brief": "/tmp/sa/demo/brief.md", "profile": "pool"}


def test_a_ledger_parent_host_rides_along(tmp_path):
    j = Jobs(ledger(tmp_path / "ledger.jsonl", dict(START, ts=iso(T0), parent_host="laptop")))
    got = j.for_session("S1")
    assert got["parent_host"] == "laptop" and got["parent_session"] == "P"


def test_a_bad_parent_host_is_dropped(tmp_path):
    """The host id becomes part of a session key: anything that isn't host-key-safe text is ignored."""
    for i, bad in enumerate(("lap top", 5, "", None, "../x", "pi/evil", "x" * 65, "laptop\n")):
        p = ledger(tmp_path / f"ledger{i}.jsonl", dict(START, sid=f"S{i}", job=f"J{i}", ts=iso(T0), parent_host=bad))
        got = Jobs(p).for_session(f"S{i}")
        assert "parent_host" not in got and got["parent_session"] == "P", bad


def test_indexer_nests_under_the_ledgers_host_else_its_own(tmp_path):
    cfg = CollectorConfig(claude_roots=[str(tmp_path / "claude")], pi_roots=[], backfill_days=30)
    ix = Indexer(cfg, "specul8", CollectorState(tmp_path / "c.db"), lambda k, p: None)
    with_host = ledger(tmp_path / "a.jsonl", dict(START, sid="S_A", ts=iso(T0), parent_host="laptop"))
    without = ledger(tmp_path / "b.jsonl", dict(START, sid="S_B", job="J2", ts=iso(T0)))
    f = tmp_path / "proj" / "x.jsonl"
    f.parent.mkdir(parents=True)
    f.write_text("{}\n")
    ix.jobs = Jobs(with_host)
    got = ix._meta({"session_id": "S_A", "cwd": str(tmp_path)}, "specul8/claude/S_A", f, "claude", f.stat())
    assert got["parent_key"] == "laptop/claude/P"
    ix.jobs = Jobs(without)
    got = ix._meta({"session_id": "S_B", "cwd": str(tmp_path)}, "specul8/claude/S_B", f, "claude", f.stat())
    assert got["parent_key"] == "specul8/claude/P"