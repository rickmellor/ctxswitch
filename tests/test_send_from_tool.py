"""A message that says it is from a TOOL (a watchdog, a daemon) rather than from the operator: what the hub stores
and refuses, the head the collector delivers it with, and the turn recorded as nobody's prompt."""
import json
from pathlib import Path

from starlette.testclient import TestClient
from test_agent_messages import H, _store

from ctxswitch.collector import deliver
from ctxswitch.common import inject
from ctxswitch.hub.api import Hub
from ctxswitch.hub.store import Store

TOOL = "saint-watch"
T0 = "2026-10-29T10:00:00Z"                      # when the session last ran
HEAD = deliver.message_text("", "claude", from_tool=TOOL)


def _post(c, to, **body):
    return c.post(f"/v1/sessions/{to}/messages", headers=H, json={"body": "disk at 95%", **body})


def test_hub_keeps_a_tools_name_and_refuses_a_second_sender(tmp_path):
    store = _store(tmp_path)
    c = TestClient(Hub(store, token="t").app())
    mid = _post(c, "devbox/claude/s2", from_tool=TOOL).json()["id"]
    assert (store.messages("devbox/claude/s2")[0]["from_tool"], store.messages("devbox/claude/s2")[0]["from_key"]) == (TOOL, None)
    got = [m for m in store.outbox("devbox") if m["id"] == mid][0]          # a tool's message is no agent's, so it goes out
    assert got["from_tool"] == TOOL and got["from_key"] is None
    r = _post(c, "devbox/claude/s2", from_tool="saint watch")
    assert r.status_code == 400 and r.json()["error"] == "from_tool must be 1-40 letters, digits, . _ -"
    assert _post(c, "devbox/claude/s2", from_tool="x" * 41).status_code == 400
    for extra in ({"from_key": "laptop/claude/s1"}, {"origin": "phone@bridge"}):
        r = _post(c, "devbox/claude/s2", from_tool=TOOL, **extra)
        assert r.status_code == 400 and r.json()["error"] == "a message has one sender: from_key, origin or from_tool", extra
    r = _post(c, "devbox/claude/s2", from_tool=TOOL, answers="3:plain")
    assert r.status_code == 400 and r.json()["error"] == "a tool's message answers no question"
    assert len(store.messages("devbox/claude/s2")) == 1                  # every refusal left no row behind


def test_a_tools_message_heads_every_harness_and_reads_as_not_the_operator():
    for harness in ("claude", "pi", "agy"):
        text = deliver.message_text("hi", harness, from_tool=TOOL)
        assert text.startswith(f"{inject.TOOL_HEAD} ({TOOL}")       # the head word for word, then who sent it
        assert inject.not_operator(text) and not inject.not_operator(deliver.message_text("hi", harness))
    body = json.loads(deliver.line("claude", "s1", "hi", 7, from_tool=TOOL))["message"]["content"]
    assert body.startswith(HEAD) and body.endswith("hi")


def test_a_turn_of_a_tools_message_is_neither_yours_nor_a_peer_s(tmp_path):
    store = Store(tmp_path / "hub.db")
    key = "laptop/claude/s1"
    store.upsert_session({"key": key, "host_id": "laptop", "harness": "claude", "session_id": "s1", "cwd": "/r",
                          "last_activity": T0})
    mid = store.add_message(key, "disk at 95%", "laptop", from_tool=TOOL)
    store.set_liveness("laptop", [{"key": key, "status": "idle", "status_since": T0, "pid": 1, "socket": "/x"}])
    store.set_message_status(mid, "laptop", "sent")                      # only a `sent` message matches a turn
    turn = {"idx": 0, "started_at": "2026-10-29T10:01:00Z", "user_text": f"{HEAD}disk at 95%", "assistant_text": "checked",
            "tally": {}, "asks": [], "events": [], "complete": False, "offset_end": 10, "user_origin": "human"}
    store.upsert_turns(key, [turn], None)
    t = json.loads(store.db.execute("SELECT data FROM turns WHERE key=? AND idx=0", (key,)).fetchone()[0])
    # a tool's delivery is nobody's prompt: not "human" (yours) and not "peer" (another session's)
    assert (t["user_origin"], t["message_id"], t.get("from_key")) == ("tool", mid, None)