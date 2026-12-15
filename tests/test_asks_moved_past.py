"""An open question the session has moved past is not offered as open."""
from ctxswitch.hub.store import Store

KEY = "laptop/claude/s1"
Q = "Tabs or spaces?"
T0, T1, T2 = "2026-10-29T10:00:00Z", "2026-10-29T10:05:00Z", "2026-10-29T11:00:00Z"


def _session(store, key=KEY, when=T0):
    h, harness, sid = key.split("/")
    store.upsert_session({"key": key, "host_id": h, "harness": harness, "session_id": sid, "title": sid, "cwd": "/r",
                          "repo_root": "/r", "repo_remote": "git@github.com:me/proj.git", "git_branch": "main",
                          "last_activity": when})


def _turn(idx, user, agent="", t=T0, origin="human", asks=()):
    return {"idx": idx, "started_at": t, "ended_at": t, "user_text": user, "user_origin": origin,
            "assistant_text": agent, "tally": {}, "asks": list(asks), "events": [], "complete": True,
            "offset_end": idx * 100 + 10}


def _ask(ref=Q, text=Q, kind="plain", answered=False):
    return {"ref": ref, "kind": kind, "text": text, "answered": answered, "answer": None, "answered_at": None}


def _store(tmp_path, later_turns):
    """A session whose first turn asks ``Q`` unanswered, followed by ``later_turns``."""
    store = Store(tmp_path / "hub.db")
    _session(store)
    store.upsert_turns(KEY, [_turn(0, "set up the repo", Q, asks=[_ask()]), *later_turns], None)
    return store


def test_a_later_prompt_takes_the_question_off_open_and_attention(tmp_path):
    store = _store(tmp_path, [_turn(1, "actually, use spaces", "noted", t=T1, origin="human")])
    row = store.session(KEY)
    assert row["open_asks"] == []
    assert store.attention() == []
    assert [a["text"] for a in row["asks"]] == [Q]          # the history keeps it


def test_a_question_nobody_answered_stays_open(tmp_path):
    store = _store(tmp_path, [_turn(1, "", "", t=T1, origin="human")])
    row = store.session(KEY)
    assert [a["text"] for a in row["open_asks"]] == [Q]
    assert any(i.get("text") == Q for i in store.attention())


def test_a_later_command_wrapper_does_not_hide_it(tmp_path):
    store = _store(tmp_path, [_turn(1, "<task-notice>resumed</task-notice>", "", t=T1, origin="human")])
    row = store.session(KEY)
    assert [a["text"] for a in row["open_asks"]] == [Q]
    assert any(i.get("text") == Q for i in store.attention())