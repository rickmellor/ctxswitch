"""The detail card answers from memory at once, then refreshes: selecting a row must not leave the previous
session's card up while the hub takes its time.

Every test here drives a real board (``App.run_test``, the way the other board tests do) with a fake client whose
``session()`` blocks on a ``threading.Event``, so "before the hub answered" is a fact about the test and not a race
against a sleep. The card is read as it is rendered — ``#detail_text``'s content — at the moment the hub has not
yet replied."""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

import pytest

from ctxswitch.client.tui import app as tui
from ctxswitch.common.config import Config

NOW = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)
A, B = "laptop/claude/a1", "laptop/claude/b2"
SIZE = (40, 24)


def _ago(mins: int) -> str:
    return (NOW - timedelta(minutes=mins)).isoformat().replace("+00:00", "Z")


def _sess(key, *, title, status="idle", **kw) -> dict:
    """One session row as the hub's list hands it: enough for the card's header and nothing of a detail body."""
    return {"key": key, "host_id": key.split("/", 1)[0], "harness": "claude", "session_id": key.rsplit("/", 1)[-1],
            "title": title, "cwd": "/r/webapp", "live_status": status, "status_since": _ago(20),
            "last_activity": _ago(2), "started_at": _ago(60), "repo_root": "/r/webapp", "git_branch": "main",
            "turn_count": 3, "meta": {}, "open_asks": [], "parent_key": "", "job": "", "job_status": "",
            "job_brief": "", **kw}


def _detail(key, *, title, turns=None, **kw) -> dict:
    """A session as ``GET /v1/sessions/<key>`` answers it: the row plus the fields only a detail carries."""
    return {"key": key, "host_id": key.split("/", 1)[0], "harness": "claude", "session_id": key.rsplit("/", 1)[-1],
            "title": title, "cwd": "/r/webapp", "live_status": "idle", "status_since": _ago(20),
            "last_activity": _ago(2), "started_at": _ago(60), "repo_root": "/r/webapp", "git_branch": "main",
            "turn_count": 3, "meta": {}, "open_asks": [], "parent_key": "", "job": "", "job_status": "",
            "job_brief": "", "turns": turns or [], "asks": [], "ledger": [], "messages": [], "misplaced": [],
            "children_keys": [], **kw}


class SlowClient:
    """The hub as the board's tests need it, with ``session()`` held until the test lets it go — a thread worker
    waiting on a hub that takes its time, which is the honest model of a slow one. ``memo`` is what the client's own
    detail memo holds (``cached_session``), and ``fail`` makes every fetch raise, as a hub that is down does."""

    def __init__(self, rows, memo=None, fail=False, bodies=None, fresh_turns=None):
        self.rows = rows
        self.memo = memo or {}                             # {(key, turns): body}, what the client's memo holds
        self.bodies = bodies or {}                        # {key: body or False}, what session() answers
        self.fail = fail
        self.fresh_turns = fresh_turns or []              # the turns a fresh (non-memo) fetch answers with
        self.calls: list[tuple] = []
        self.release = threading.Event()
        self.entered = threading.Event()

    def sessions(self, host=None, live_only=False):
        return {"sessions": [dict(x) for x in self.rows], "change": 1}

    def session(self, key, turns=50, fresh=False):
        self.calls.append((key, turns, fresh))
        self.entered.set()
        self.release.wait(10)
        if self.fail:
            raise ConnectionError("hub down")
        if key in self.bodies:                             # a test said what this key answers, None included
            return self.bodies[key]
        row = next((x for x in self.rows if x["key"] == key), {"key": key})
        return dict(row, turns=list(self.fresh_turns), asks=[], ledger=[], messages=[])

    def cached_session(self, key, turns=50):
        return self.memo.get((key, turns))

    def attention(self, host=None):
        return {"items": []}

    def hosts(self):
        return [{"host_id": "laptop"}]

    def viewed(self, key, at):
        pass

    def spend(self, frm, to, host=None):
        return None

    def ws_url(self):
        return "ws://x/v1"


def _board(monkeypatch, tmp_path, rows, client) -> tui.CtxApp:
    """A board on ``rows`` with ``client`` as its hub: tmux out, the panel's state files in the test's tmp dir, so
    nothing here reads or writes the operator's own board state."""
    cfg = Config()
    cfg.hub.token = "t"
    cfg.collector.host_id = "laptop"
    monkeypatch.setattr(tui, "METRICS_FILE", tmp_path / "metrics-panel")
    monkeypatch.setattr(tui, "_pool_panel_state", lambda: False)
    monkeypatch.setattr(tui.control.deck_settings, "FILE", tmp_path / "deck-settings")
    monkeypatch.setattr(tui.tmux, "in_tmux", lambda: False)
    monkeypatch.setattr(tui.tmux, "reap_viewer", lambda *a, **k: None)
    monkeypatch.setattr(tui.tmux, "restore_viewer", lambda *a, **k: None)
    monkeypatch.setattr(tui.tmux, "panes", lambda *a, **k: [])
    monkeypatch.setattr(tui.tmux, "visible_key", lambda ps=None, sessions=None: None)
    monkeypatch.setattr(tui.tmux, "on_screen_keys", lambda ps=None, sessions=None: set())
    monkeypatch.setattr(tui.tmux, "reach_all", lambda sessions, host=None, ssh=None: {})
    monkeypatch.setattr(tui.CtxApp, "listen_ws", lambda self: None)
    monkeypatch.setattr(tui.CtxApp, "join_tmux", lambda self: None)
    monkeypatch.setattr(tui, "datetime", _Frozen)           # ages measured from NOW, so the card is the card
    app = tui.CtxApp(cfg, None)
    app.client = client
    return app


class _Frozen(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW if tz is None else NOW.astimezone(tz)


def _card(app) -> str:
    return app.query_one("#detail_text").render().plain


def _first_line(app) -> str:
    return _card(app).splitlines()[0]


@pytest.fixture
def rows():
    return [_sess(A, title="alpha work"), _sess(B, title="bravo work")]


async def test_the_card_shows_the_new_session_before_the_hub_answers(monkeypatch, tmp_path, rows):
    """Selecting row B while A's card is up: B's title and the syncing line are on the card while B's fetch is still
    out, and the syncing line is gone once the body arrives."""
    client = SlowClient(rows)
    app = _board(monkeypatch, tmp_path, rows, client)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause(1)                                  # the board loads; A's fetch is out, so the card is empty
        assert app.selected == A
        client.release.set(); await pilot.pause(0.5)          # A's body lands: its card is up
        assert "alpha work" in _card(app)
        client.release = threading.Event(); client.entered.clear()
        await pilot.press("2")
        await pilot.pause(0.2)                                # the card moves with the highlight, not with the hub
        assert app.selected == B
        card = _card(app)
        assert "bravo work" in card and "alpha work" not in card
        assert client.calls[-1] == (B, 8, True) and client.entered.is_set() and not client.release.is_set()
        assert "syncing" in card                              # B's fetch is out: the card says so
        assert "LAST EXCHANGE" not in card                    # a list row carries no turns: the header is all there is
        client.release.set()
        await pilot.pause(0.5)
        card = _card(app)
        assert "syncing" not in card and "bravo work" in card
        assert [c[:2] for c in client.calls] == [(A, 8), (B, 8)]


async def test_a_cached_body_is_the_card_at_once(monkeypatch, tmp_path, rows):
    """A detail the client already fetched answers the card in full — its LAST EXCHANGE, not just the row's header —
    while the hub is still being asked for the latest."""
    def _turn(idx, user, said):
        return {"idx": idx, "started_at": _ago(10 - idx), "user_text": user, "user_origin": "human",
                "assistant_text": said, "tally": {}, "events": [], "complete": True}
    memo_turn = _turn(0, "go", "Done.")                     # what the memo holds
    latest_turn = _turn(1, "again", "Done again.")         # what the hub's fresh fetch answers
    memo = {(B, 8): _detail(B, title="bravo work", turns=[memo_turn])}
    client = SlowClient(rows, memo=memo, fresh_turns=[memo_turn, latest_turn])
    app = _board(monkeypatch, tmp_path, rows, client)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await pilot.press("2")
        await pilot.pause()
        card = _card(app)
        assert "bravo work" in card and "LAST EXCHANGE" in card and "Done." in card   # memory's body, in full
        assert "syncing" in card and not client.release.is_set()
        client.release.set()
        await pilot.pause(0.5)
        card = _card(app)
        assert "syncing" not in card and "bravo work" in card
        # refreshed from the hub's latest, not the memo: the newest exchange leads LAST EXCHANGE, and the memo's fell
        assert "LAST EXCHANGE\nyou" in card and "Done again." in card
        assert "EARLIER" in card and "#0 10m go" in card and "Done." in card   # the memo's exchange, now earlier


async def test_a_hub_that_does_not_answer_leaves_memory_up_and_says_so(monkeypatch, tmp_path, rows):
    """A fetch that raises leaves the card memory painted and the syncing line saying the hub is unreachable; nothing
    escapes the worker."""
    client = SlowClient(rows, fail=True)
    app = _board(monkeypatch, tmp_path, rows, client)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await pilot.press("2")
        await pilot.pause()
        assert "bravo work" in _card(app) and "syncing" in _card(app)
        client.release.set()
        await pilot.pause(0.5)
        card = _card(app)
        assert "hub unreachable" in card and "syncing" not in card
        assert "bravo work" in card                            # what memory held is still what the card shows


async def test_a_session_with_nothing_fetched_for_it_says_there_is_no_detail(monkeypatch, tmp_path, rows):
    """The hub answers nothing for the row (an older hub, or a session it dropped): the header stays, and the line says
    there is no detail — not that the hub is unreachable."""
    client = SlowClient(rows, bodies={B: None})             # the hub says nothing about B
    app = _board(monkeypatch, tmp_path, rows, client)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await pilot.press("2")
        await pilot.pause()
        assert "bravo work" in _card(app)
        client.release.set()
        await pilot.pause(0.5)
        card = _card(app)
        assert "no detail" in card and "hub unreachable" not in card and "syncing" not in card
        assert "bravo work" in card


async def test_the_fetch_asks_the_hub_for_the_latest_not_the_memo(monkeypatch, tmp_path, rows):
    """The board always wants the hub's latest: the memo is for the instant first paint only, so the fetch that
    refreshes the card says ``fresh``."""
    client = SlowClient(rows, memo={(B, 8): _detail(B, title="stale")})
    app = _board(monkeypatch, tmp_path, rows, client)
    async with app.run_test(size=SIZE) as pilot:
        await pilot.pause()
        await pilot.press("2")
        await pilot.pause()
        client.release.set()
        await pilot.pause(0.5)
        assert (B, 8, True) in client.calls
        assert "stale" not in _card(app) and "bravo work" in _card(app)