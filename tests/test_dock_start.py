"""The dock on the board's restart page (`modal` "start"): the top row is the page's recent sessions, then the
harnesses its host can start; the bottom row is host / cancel / next, then cancel / launch. No device, no board —
the layout is pure, and every request it returns is what the board would be sent."""
from __future__ import annotations

from ctxswitch.client import dock
from ctxswitch.client.dock import ACTION_CODES, DockLayout, dock_slot

LEFT, RIGHT, PRESS = 0x70, 0x71, 0x36
RECENTS = [{"key": f"laptop/claude/r{i}", "title": f"recent {i}", "marked": False} for i in range(1, 8)]
OPTIONS = [{"n": 1, "label": "claude · max"}, {"n": 2, "label": "pi"}, {"n": 3, "label": "shell"}]


def _state(cursor=0, recents=RECENTS, options=OPTIONS, host="laptop", modal="start", marked=0):
    start = {"cursor": cursor, "marked": marked, "host": host, "hosts": ["laptop", "gpu-host"], "recents": recents}
    return {"rows": [{"n": 1, "key": "laptop/claude/live", "title": "live", "host": "laptop", "state": "busy"}],
            "selected_key": "laptop/claude/live", "modal": modal, "options": options if modal == "start" else [],
            "start": start if modal == "start" else None}


def _on_page(**kw) -> tuple[DockLayout, dict]:
    lay, st = DockLayout(), _state(**kw)
    lay.follow(st)
    return lay, st


def _lines(faces, i):
    return faces[dock_slot(i)].lines


def test_the_restart_key_says_restart_and_sends_the_board_s_start():
    lay = DockLayout()
    st = _state(modal=None)
    lay.follow(st)
    assert _lines(lay.plan(st), 5) == ("restart",)
    assert lay.on_input(st, ACTION_CODES[0], True, 0.0) == [{"cmd": "start"}]


def test_the_page_coming_up_shows_its_recent_sessions_and_host_cancel_next():
    lay, st = _on_page(cursor=1)
    faces = lay.plan(st)
    assert [_lines(faces, i) for i in range(5)] == [(f"recent {i}",) for i in range(1, 6)]
    assert [faces[dock_slot(i)].top_bar for i in range(5)] == [False, True, False, False, False], \
        "the page's cursor row wears the bar: it is where a launch would start"
    assert [_lines(faces, 5 + i) for i in range(5)] == [("host", "laptop"), ("cancel",), ("next",), (), ()]
    assert faces[1].lines == ("recent 2",) and "restart · on laptop" in faces[1].small[0]


def test_a_session_key_ticks_exactly_that_session():
    lay, st = _on_page()
    assert lay.on_input(st, 0x03, True, 0.0) == [{"cmd": "mark", "key": "laptop/claude/r3"}]
    assert lay.on_input(st, 0x03, False, 0.0) == [], "a release sends nothing"


def test_turning_walks_the_page_s_own_cursor_and_stops_at_its_ends():
    lay, st = _on_page(cursor=0)
    assert lay.on_input(st, LEFT, False, 0.0) == [], "already on the first row: nothing to move onto"
    assert lay.on_input(st, RIGHT, False, 0.1) == [{"cmd": "move", "delta": 1}]
    lay, st = _on_page(cursor=6)
    assert lay.on_input(st, RIGHT, False, 0.0) == []


def test_the_window_follows_the_page_s_cursor_past_the_fifth_row():
    lay, st = _on_page(cursor=0)
    st = _state(cursor=6)
    lay.follow(st)
    assert [_lines(lay.plan(st), i) for i in range(5)] == [(f"recent {i}",) for i in range(3, 8)]


def test_a_lit_press_ticks_the_cursor_row_and_an_unlit_one_moves_to_the_buttons():
    lay, st = _on_page(cursor=2)
    assert lay.on_input(st, PRESS, True, 0.0) == [], "no glow yet: the press moves the knob to the bottom row"
    assert lay.row == dock.ACTIONS_ROW
    assert lay.on_input(st, PRESS, True, 1.0) == [{"cmd": "start_host"}], "lit, on the first button: host"
    assert lay.on_input(st, PRESS, True, 10.0) == [] and lay.row == dock.SESSIONS, "unlit again: back to the top"
    lay.on_input(st, RIGHT, False, 11.0)
    assert lay.on_input(st, PRESS, True, 11.5) == [{"cmd": "mark", "key": "laptop/claude/r3"}]
    assert lay.on_input(st, PRESS, True, 12.0) == [{"cmd": "mark", "key": "laptop/claude/r3"}], \
        "pressing again is the untick: the board toggles, the dock stays on the row"


def test_the_knob_on_the_buttons_stops_at_the_last_one():
    lay, st = _on_page()
    lay.on_input(st, PRESS, True, 0.0)                    # unlit: over to the buttons
    for t in (0.1, 0.2, 0.3, 0.4):
        lay.on_input(st, RIGHT, False, t)
    assert lay.action_cursor == 2
    assert lay.on_input(st, PRESS, True, 0.5) == [], "next is the dock's own step: the board hears nothing"
    assert lay.start_step == dock.START_HARNESS


def test_host_and_cancel_are_the_board_s():
    lay, st = _on_page()
    assert lay.on_input(st, ACTION_CODES[0], True, 0.0) == [{"cmd": "start_host"}]
    assert lay.on_input(st, ACTION_CODES[1], True, 0.0) == [{"cmd": "cancel"}]
    assert lay.on_input(st, ACTION_CODES[3], True, 0.0) == [], "a blank key does nothing"


def test_next_shows_the_harnesses_and_cancel_launch():
    lay, st = _on_page(cursor=1)
    assert lay.on_input(st, ACTION_CODES[2], True, 0.0) == []
    faces = lay.plan(st)
    assert [_lines(faces, i) for i in range(5)] == [("claude", "max"), ("pi",), ("shell",), (), ()]
    assert [faces[dock_slot(i)].top_bar for i in range(3)] == [True, False, False]
    assert [_lines(faces, 5 + i) for i in range(5)] == [("cancel",), ("launch",), (), (), ()]
    assert faces[1].lines == ("launch claude · max",) and faces[1].small == ("on laptop · in recent 2",)


def test_a_harness_key_picks_it_and_launch_starts_it():
    lay, st = _on_page()
    lay.on_input(st, ACTION_CODES[2], True, 0.0)          # next
    assert lay.on_input(st, 0x02, True, 0.0) == [], "picking is the dock's: the board hears nothing yet"
    assert lay.plan(st)[dock_slot(1)].top_bar
    assert lay.on_input(st, ACTION_CODES[1], True, 0.0) == [{"cmd": "pick", "n": 2}]
    assert lay.on_input(st, ACTION_CODES[0], True, 0.0) == [{"cmd": "cancel"}]


def test_the_knob_walks_the_harnesses_and_a_lit_press_launches():
    lay, st = _on_page()
    lay.on_input(st, ACTION_CODES[2], True, 0.0)
    for t in (1.0, 1.1, 1.2, 1.3):
        assert lay.on_input(st, RIGHT, False, t) == []
    assert lay.harness == 2, "clamped at the last harness"
    assert lay.on_input(st, PRESS, True, 1.5) == [{"cmd": "pick", "n": 3}]


def test_another_host_s_harnesses_reset_a_pick_past_their_end():
    lay, st = _on_page()
    lay.on_input(st, ACTION_CODES[2], True, 0.0)
    lay.on_input(st, 0x03, True, 0.0)
    st = _state(options=OPTIONS[:1], host="gpu-host")
    lay.follow(st)
    assert lay.harness == 0 and lay.on_input(st, ACTION_CODES[1], True, 0.0) == [{"cmd": "pick", "n": 1}]


def test_the_page_going_away_puts_the_dock_back_and_a_new_one_starts_on_step_one():
    lay, st = _on_page()
    lay.on_input(st, ACTION_CODES[2], True, 0.0)
    off = _state(modal=None)
    lay.follow(off)
    assert lay.start_step is None
    assert _lines(lay.plan(off), 5) == ("restart",) and _lines(lay.plan(off), 0) == ("live",)
    lay.follow(_state())
    assert lay.start_step == dock.START_SESSIONS


def test_nothing_to_resume_still_offers_next():
    lay, st = _on_page(recents=[])
    faces = lay.plan(st)
    assert all(_lines(faces, i) == () for i in range(5))
    assert faces[1].lines == ("nothing to resume",)
    assert lay.on_input(st, RIGHT, False, 0.0) == [], "no row to move onto"
    assert lay.on_input(st, PRESS, True, 0.5) == [], "lit, but no session under the cursor: nothing to resume"
    lay.on_input(st, ACTION_CODES[2], True, 1.0)
    assert lay.start_step == dock.START_HARNESS


def test_a_marked_session_says_so():
    recents = [dict(RECENTS[0], marked=True), *RECENTS[1:]]
    lay, st = _on_page(recents=recents, marked=1)
    faces = lay.plan(st)
    assert _lines(faces, 0) == ("✓ recent 1",) and "1 marked" in faces[1].small[0]
    assert faces[dock_slot(0)].accent == dock.CURSOR and faces[dock_slot(1)].accent is None


def test_launch_resumes_the_ticked_sessions_rather_than_starting_a_harness():
    recents = [dict(RECENTS[0], marked=True), dict(RECENTS[1], marked=True), *RECENTS[2:]]
    lay, st = _on_page(recents=recents, marked=2)
    lay.on_input(st, ACTION_CODES[2], True, 0.0)          # next
    faces = lay.plan(st)
    assert faces[1].lines == ("resume 2 ticked",)
    assert all(faces[dock_slot(i)].dim and not faces[dock_slot(i)].top_bar for i in range(3)), \
        "the harnesses do not apply to a resume"
    assert lay.on_input(st, ACTION_CODES[1], True, 0.0) == [{"cmd": "submit"}]
    for t in (1.0, 1.1):
        lay.on_input(st, RIGHT, False, t)
    assert lay.on_input(st, PRESS, True, 1.5) == [{"cmd": "submit"}], "the knob's launch too"
