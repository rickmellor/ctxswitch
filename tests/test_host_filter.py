"""``h`` set to this host: the board shows this host's sessions, plus another host's live session only while that
session has a window in THIS host's tmux — the window starting it from here opens (``tmux.new_remote_agent``) and the
window closing takes it back off.

The tmux session name in a session's ``tmux_at`` used to count on its own, but every host's own board starts its
sessions in its own ``ctx`` tmux, so that said nothing about being driven from here and one host's ``h`` listed every
other host's whole board. The local tmux side is patched here the way the board tests patch it; a fake client hands
the board the hub's rows.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

from ctxswitch.client import tmux
from ctxswitch.client.tui import app as tui
from ctxswitch.common.config import Config

NOW = datetime(2026, 11, 4, 12, 0, 0, tzinfo=timezone.utc)
HERE, THERE = "devbox", "gpu-host"
K_HOME = f"{HERE}/claude/aaaa"                        # running here, on this host
K_REMOTE = f"{THERE}/claude/bbbb"                     # running over there, driven from here: a window here too
K_THEIRS = f"{THERE}/claude/cccc"                     # running over there, started there


def _ago(mins: int) -> str:
    return (NOW - timedelta(minutes=mins)).isoformat().replace("+00:00", "Z")


def _sess(key, *, status="busy", tmux_at="", **kw):
    s = {"key": key, "host_id": key.split("/", 1)[0], "harness": "claude", "session_id": key.rsplit("/", 1)[-1],
         "title": "ctx switch", "live_status": status, "status_since": _ago(20), "last_activity": _ago(2),
         "started_at": _ago(60), "cwd": "/r/app", "repo_root": "/r/app", "git_branch": "main", "turn_count": 3,
         "meta": {}, "open_asks": [], "parent_key": "", "job": "", "job_status": "", "job_brief": "",
         "tmux_at": tmux_at}
    return {**s, **kw}


class FakeClient:
    """The hub: ``mine`` answers the board's filtered list, ``all_live`` the unfiltered live list."""

    def __init__(self, mine, all_live):
        self.mine, self.all_live = mine, all_live
        self.calls: list[tuple] = []

    def sessions(self, host=None, live_only=False):
        self.calls.append((host, live_only))
        rows = self.mine if host == HERE else self.all_live
        return {"sessions": [dict(x) for x in rows], "change": 1}

    def attention(self, host=None):
        return {"items": []}

    def hosts(self):
        return [{"host_id": HERE}, {"host_id": THERE}]

    def viewed(self, key, at):
        pass


def _board(monkeypatch, mine, all_live, pane_keys):
    """A board filtered to this host, whose tmux holds a window per key in ``pane_keys``."""
    cfg = Config(); cfg.hub.token = "t"; cfg.collector.host_id = HERE
    app = tui.CtxApp(cfg, HERE)
    app.client = FakeClient(mine, all_live)
    panes = [tmux.Pane(f"%{i}", f"@{i}", "ctx", 0, 1000 + i, k, tmux.REMOTE_SESSION, "agent")
             for i, k in enumerate(pane_keys)]
    monkeypatch.setattr(tui.tmux, "panes", lambda *a, **k: panes)
    monkeypatch.setattr(tui.tmux, "restore_viewer", lambda *a, **k: None)
    monkeypatch.setattr(tui.tmux, "reap_viewer", lambda *a, **k: None)
    monkeypatch.setattr(tui.tmux, "visible_key", lambda ps=None, sessions=None: None)
    monkeypatch.setattr(tui.tmux, "on_screen_keys", lambda ps=None, sessions=None: set())
    monkeypatch.setattr(tui.tmux, "reach_all", lambda sessions, host=None, ssh=None: {})
    monkeypatch.setattr(tui.CtxApp, "listen_ws", lambda self: None)
    monkeypatch.setattr(tui.CtxApp, "join_tmux", lambda self: None)
    monkeypatch.setattr(tui.CtxApp, "today_spend", lambda self: None)
    app.seen: list[list[str]] = []                      # what each refresh handed the table
    app.apply_data = lambda sessions, *a, **kw: app.seen.append([s["key"] for s in sessions])
    return app


async def _shown(app) -> list[str]:
    """The keys the board's own refresh ends up showing. It runs as a thread worker, so it runs inside the app's loop,
    and the loop has to be left alone while that thread does the hub calls."""
    async with app.run_test(size=(40, 24)) as pilot:
        app.refresh_data()
        for _ in range(40):                             # the worker's own deadline, well under the 10 s a test gets
            await pilot.pause(0.05)
            if app.seen:
                break
        assert app.seen, "the refresh never delivered a list"
    return app.seen[0]


async def test_another_host_session_in_its_own_ctx_tmux_with_no_window_here_is_not_added(monkeypatch):
    """The bug: over there its own board started it in tmux session "ctx", which is every host's name for it — so a
    host filter of "this host" listed the other host's whole board."""
    app = _board(monkeypatch, [_sess(K_HOME)], [_sess(K_HOME), _sess(K_REMOTE, tmux_at="ctx:@3.%4")], [K_HOME])
    assert await _shown(app) == [K_HOME]


async def test_another_host_session_with_a_window_here_is_added_once_and_this_host_is_not_duplicated(monkeypatch):
    """n's remote start opens the view window here, and that is what puts it under this host's filter — once, and the
    session that runs here stays the one row it already was."""
    app = _board(monkeypatch, [_sess(K_HOME)],
                 [_sess(K_HOME), _sess(K_REMOTE, tmux_at=f"{tmux.REMOTE_SESSION}:@3.%4"), _sess(K_THEIRS,
                                                                                                  tmux_at="ctx:@7.%9")],
                 [K_HOME, K_REMOTE])
    assert await _shown(app) == [K_HOME, K_REMOTE]
