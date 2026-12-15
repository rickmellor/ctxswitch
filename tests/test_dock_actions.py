"""`ctx dock`'s second row and the two-row knob: the bottom row's five commands, the modal's answers, and knob 4
pointing at one of the two rows — all as pure decisions, and the paint that follows them.

The fakes and the fixtures come from `tests/test_dock.py` (imported, not copied), so what is checked here is the same
device and the same board those tests use. Every time-dependent check passes its own `t`: nothing here sleeps."""
from __future__ import annotations

import pytest

from ctxswitch.client import dock
from ctxswitch.client.deck import ACTION_BG, CONFIRM_BG, END_BG
from ctxswitch.client.dock import (ACTION_CODES, ACTION_CMDS, ACTIONS, ACTIONS_ROW, CURSOR_SHOW_S, DockApp, DockFace,
                                   DockLayout, KILL_CODE, SESSIONS)
from tests.test_dock import FakeBoard, FakeDevice, board_state, many, parse_report, report, row

pytestmark = pytest.mark.timeout(10)

KNOB_RIGHT = report(0x71)                # knob 4 turned right: one report per detent, no state byte
KNOB_LEFT = report(0x70)
KNOB_PRESS = report(0x36, 0x01)
BOTTOM_CODES = (0x06, 0x07, 0x08, 0x09, 0x0a)
BOTTOM_SLOTS = (6, 7, 8, 9, 10)          # the image slots the bottom row goes to, left to right
ALL_SLOTS = tuple(sorted((1, 2, 3, 4) + (6, 7, 8, 9, 10) + (11, 12, 13, 14, 15)))
                                         # all fourteen faces: four strip zones, five keys below, five above — the
                                         # slot 5 gap is not a face the dock has
GLOW_OFF = 104.0                          # outside CURSOR_SHOW_S of a touch at 100.0: the glow has gone out


def bottom(faces: dict) -> list:
    """The bottom row's faces out of a plan, left to right."""
    return [faces[slot] for slot in BOTTOM_SLOTS]


# ----------------------------------------------------------------------------------------------- the bottom row


def test_the_bottom_row_is_the_five_commands_over_the_mk2_colours():
    lay = DockLayout()
    state = board_state(rows=many(3))
    faces = bottom(lay.plan(state, GLOW_OFF))
    assert [f.lines for f in faces] == [(label,) for label in dock.ACTION_LABELS]
    assert [f.bg for f in faces] == [ACTION_BG, ACTION_BG, END_BG, END_BG, ACTION_BG]
    assert all(not f.cursor for f in faces), "the glow is on the focused row only"


def test_the_bottom_keys_are_the_measured_codes_and_send_the_mk2_commands_in_order():
    lay = DockLayout()
    state = board_state(rows=many(3))
    sent = [lay.on_input(state, code, True, 10.0) for code in BOTTOM_CODES]
    assert sent == [[{"cmd": cmd}] for cmd in ("start", "new", "end", "detach", "exchange")]
    assert ACTION_CODES == BOTTOM_CODES and lay.on_input(state, 0x08, False, 10.0) == []


def test_a_bottom_key_sends_nothing_with_no_board():
    lay = DockLayout()
    assert lay.on_input(None, 0x07, True, 10.0) == []


@pytest.mark.parametrize("modal", ["picker", "start", "input", "spend"])
def test_a_bottom_key_under_a_modal_is_a_cancel(modal):
    """A modal is the board's to answer: whatever the bottom row says, its key is `cancel`, and the kill key says so
    too — under every modal but the confirm."""
    lay = DockLayout()
    state = {**board_state(rows=many(3)), "modal": modal}
    faces = bottom(lay.plan(state, GLOW_OFF))
    assert [f.lines for f in faces] == [("cancel",)] * len(ACTION_CMDS)
    assert [f.bg for f in faces] == [ACTION_BG] * len(ACTION_CMDS)
    assert [lay.on_input(state, code, True, 10.0) for code in BOTTOM_CODES] == [[{"cmd": "cancel"}]] * len(BOTTOM_CODES)


def test_the_kill_key_is_the_yes_while_a_confirm_is_up():
    lay = DockLayout()
    state = {**board_state(rows=many(3)), "modal": "confirm"}
    faces = bottom(lay.plan(state, GLOW_OFF))
    kill = faces[BOTTOM_CODES.index(KILL_CODE)]
    assert kill.lines == ("KILL", "✓") and kill.bg == CONFIRM_BG
    assert [f.lines for i, f in enumerate(faces) if i != BOTTOM_CODES.index(KILL_CODE)] == \
        [("cancel",)] * (len(faces) - 1)
    for code in BOTTOM_CODES:
        want = [{"cmd": "confirm", "yes": True}] if code == KILL_CODE else [{"cmd": "cancel"}]
        assert lay.on_input(state, code, True, 10.0) == want, hex(code)


def test_a_top_row_key_keeps_its_behaviour_under_a_modal():
    """The top row is the board's window, not the modal's: its key still swaps its row in."""
    lay = DockLayout()
    state = {**board_state(rows=many(3)), "modal": "picker"}
    assert lay.on_input(state, 0x03, True, 10.0) == [{"cmd": "slot", "n": 3}]
    assert lay.cursor == 3


# --------------------------------------------------------------------------------------------- the two-row knob


def test_the_knob_starts_on_the_sessions_row():
    assert DockLayout().row == SESSIONS


def test_a_turn_moves_the_focused_rows_own_cursor_and_clamps_it():
    lay = DockLayout()
    state = board_state(rows=many(5))
    lay.on_input(state, 0x71, True, 10.0)                       # right: the sessions cursor moves, as before
    assert lay.cursor == 2 and lay.row == SESSIONS
    lay.on_input(state, 0x70, True, 10.1)
    assert lay.cursor == 1
    lay.cursor_until = 10.5                                        # …so by 11.0 the glow is gone, and this press
    lay.on_input(state, 0x36, True, 11.0)                           # is the one that moves the knob over
    assert lay.row == ACTIONS_ROW and lay.action_cursor == 0
    lay.on_input(state, 0x71, True, 11.1)
    lay.on_input(state, 0x71, True, 11.2)
    lay.on_input(state, 0x71, True, 11.3)
    assert lay.action_cursor == 3 and lay.cursor == 1, "turning the actions row moved the sessions cursor too"
    for _ in range(4):
        lay.on_input(state, 0x71, True, 11.4)
    assert lay.action_cursor == len(ACTION_CMDS) - 1, "the actions cursor wrapped past the last action"
    for _ in range(len(ACTION_CMDS)):
        lay.on_input(state, 0x70, True, 11.5)
    assert lay.action_cursor == 0, "the actions cursor wrapped past the first action"
    assert lay.cursor == 1, "turning the actions row moved the sessions cursor"


def test_turning_moves_the_actions_cursor_and_the_board_hears_nothing():
    lay = DockLayout()
    state = board_state(rows=many(5))
    _switch_row(lay, state, 10.0)
    assert lay.action_cursor == 0, "switching rows moved the actions row's own position"
    assert lay.on_input(state, 0x71, True, 10.1) == []            # a turn: the board hears nothing at all
    assert lay.action_cursor == 1
    assert lay.on_input(state, 0x70, True, 10.2) == []
    assert lay.action_cursor == 0


def test_a_press_acts_on_the_row_the_knob_points_at():
    """While the glow is up the press means what the row it points at means — and never moves the knob over."""
    lay = DockLayout()
    state = board_state(rows=many(5), selected_key="laptop/claude/2")
    lay.follow(state)
    lay.on_input(state, 0x71, True, 10.0)                         # a turn lights the glow, one row along
    assert lay.on_input(state, 0x36, True, 10.2) == [{"cmd": "slot", "n": 3}]
    assert lay.row == SESSIONS and lay.cursor == 3, "a press with the glow up moved the knob over"
    assert lay.on_input(state, 0x36, True, 10.4) == [{"cmd": "slot", "n": 3}], "…and again, while it is still up"
    _switch_row(lay, state, 20.0)
    assert lay.on_input(state, 0x36, True, 20.1) == [{"cmd": "start"}], \
        "the press did not run the action the knob points at"
    assert lay.row == ACTIONS_ROW and lay.action_cursor == 0


def test_a_press_with_the_glow_gone_switches_rows_and_lights_the_glow_there():
    lay = DockLayout()
    state = board_state(rows=many(5), selected_key="laptop/claude/2")
    lay.follow(state)
    assert lay.on_input(state, 0x36, True, 10.0) == [], "the press with no glow up must send nothing"
    assert lay.row == ACTIONS_ROW and lay.cursor == 2, "switching rows moved a row's cursor"
    assert lay.cursor_until == 10.0 + CURSOR_SHOW_S, "the switch did not light the glow on the new row"
    assert lay.glowing(10.5) and not lay.glowing(GLOW_OFF)
    assert lay.on_input(state, 0x36, True, 10.5) == [{"cmd": "start"}], \
        "a second press within CURSOR_SHOW_S must activate the row it now points at"
    assert lay.row == ACTIONS_ROW, "the second press moved the knob over again"


def test_a_knob_turn_after_the_glow_went_out_stays_on_its_row():
    lay = DockLayout()
    state = board_state(rows=many(5))
    lay.on_input(state, 0x71, True, 10.0)                         # a turn lights the glow, as it always has
    lay.on_input(state, 0x36, True, 10.2)                          # …and the press acts on the row it points at
    assert lay.row == SESSIONS and lay.cursor == 2
    lay.cursor_until = 11.0                                          # …and the glow is out by 11
    assert lay.on_input(state, 0x71, True, GLOW_OFF) == [{"cmd": "select", "n": 3}], \
        "a turn is never a switch: it moved the knob over"
    assert lay.row == SESSIONS and lay.cursor == 3


def test_each_row_keeps_its_own_position_over_a_round_trip():
    lay = DockLayout()
    state = board_state(rows=many(8), selected_key="laptop/claude/3")
    lay.follow(state)
    lay.on_input(state, 0x71, True, 10.0)                        # sessions: row 4
    lay.on_input(state, 0x71, True, 10.1)                        # …row 5
    assert (lay.row, lay.cursor, lay.offset, lay.action_cursor) == (SESSIONS, 5, 0, 0)
    _switch_row(lay, state, 20.0)
    lay.on_input(state, 0x71, True, 20.1)                        # actions: the second one
    lay.on_input(state, 0x71, True, 20.2)                        # …the third
    assert (lay.row, lay.cursor, lay.offset, lay.action_cursor) == (ACTIONS_ROW, 5, 0, 2)
    assert lay.on_input(state, 0x36, True, 20.3) == [{"cmd": "end"}]
    _switch_row(lay, state, 30.0)                                # back over to the sessions row
    assert lay.row == SESSIONS and (lay.cursor, lay.offset) == (5, 0), "the sessions cursor had moved"
    assert lay.on_input(state, 0x36, True, 30.1) == [{"cmd": "slot", "n": 5}]
    _switch_row(lay, state, 40.0)
    assert lay.action_cursor == 2, "the actions row had lost its position"
    assert lay.on_input(state, 0x36, True, 40.1) == [{"cmd": "end"}]


def test_the_knob_does_nothing_while_a_modal_is_up():
    lay = DockLayout()
    state = {**board_state(rows=many(5)), "modal": "picker"}
    before = lay.row, lay.cursor, lay.action_cursor, lay.cursor_until
    assert lay.on_input(state, 0x36, True, 10.0) == []
    assert lay.on_input(state, 0x71, True, 10.1) == []
    assert lay.on_input(state, 0x70, True, 10.2) == []
    assert (lay.row, lay.cursor, lay.action_cursor, lay.cursor_until) == before


def test_the_board_highlight_follows_only_a_moved_one_and_only_on_the_sessions_row():
    lay = DockLayout()
    lay.follow(board_state(rows=many(6), selected_key="laptop/claude/1"))
    assert lay.cursor == 1
    _switch_row(lay, board_state(rows=many(6)))
    lay.follow(board_state(rows=many(6), selected_key="laptop/claude/5"))
    assert lay.cursor == 1 and lay.action_cursor == 0, "the board's highlight pulled a cursor off its row"
    lay.follow(board_state(rows=many(2), selected_key=None))
    assert lay.cursor == 1 and lay.row == ACTIONS_ROW, "a shrinking board moved the knob over"
    lay.follow(board_state(rows=many(6), selected_key=None))
    assert lay.row == ACTIONS_ROW, "a state push moved the knob over"


# ------------------------------------------------------------------------------------------------- the glow


def test_the_glow_is_on_the_focused_rows_key_only():
    lay = DockLayout()
    state = board_state(rows=many(6), selected_key="laptop/claude/3")
    lay.follow(state)
    lay.on_input(state, 0x71, True, 10.0)                         # …and one row along
    faces = lay.plan(state, 10.5)                                # within CURSOR_SHOW_S of the touch
    assert [slot for slot, f in faces.items() if f.cursor] == [14], "the sessions cursor's row's key"
    _switch_row(lay, state, 20.0)
    assert lay.action_cursor == 0, "the switch moved the actions row's own position"
    assert [slot for slot, f in lay.plan(state, 20.1).items() if f.cursor] == [6], "the first action's key"
    lay.on_input(state, 0x71, True, 20.2)
    assert [slot for slot, f in lay.plan(state, 20.3).items() if f.cursor] == [7], "the second action's key"


def test_the_glow_goes_out_with_the_clock_and_the_other_row_never_wears_it():
    lay = DockLayout()
    state = board_state(rows=many(3))
    lay.on_input(state, 0x71, True, 10.0)
    assert any(f.cursor for f in lay.plan(state, 10.0 + CURSOR_SHOW_S - 0.1).values())
    assert not any(f.cursor for f in lay.plan(state, GLOW_OFF).values()), "the glow outlived its time"
    _switch_row(lay, state, 20.0)
    lay.on_input(state, 0x71, True, 20.2)                        # a turn on the actions row lights its own key
    assert not any(f.cursor for f in lay.plan(state, GLOW_OFF).values()), \
        "the glow is up on the actions row while the knob still points at the sessions one"
    assert [slot for slot, f in lay.plan(state, 20.3).items() if f.cursor] == [7], "…and only there"


def test_a_switch_lights_the_glow_on_the_row_it_moves_to():
    lay = DockLayout()
    state = board_state(rows=many(3))
    lay.on_input(state, 0x71, True, 10.0)
    lay.on_input(state, 0x36, True, GLOW_OFF)                    # the glow gone: this press moves the knob over
    assert lay.row == ACTIONS_ROW and lay.action_cursor == 0, "the switch moved a row's cursor"
    assert [slot for slot, f in lay.plan(state, GLOW_OFF + 0.1).items() if f.cursor] == [6]
    assert not any(f.cursor for f in lay.plan(state, GLOW_OFF + CURSOR_SHOW_S).values()), \
        "the glow the switch lit outlived its time"
    assert [slot for slot, f in lay.plan(state, GLOW_OFF + CURSOR_SHOW_S - 0.1).items() if f.cursor] == [6], \
        "the glow the switch lit did not last its time"


# -------------------------------------------------------------------------------------------------- painting


async def test_the_first_paint_sends_all_fourteen_faces_and_one_stp():
    """Ten keys and four strip zones, in one batch and one STP — a dock that turns up shows the whole plastic."""
    state = board_state(rows=many(3))
    dev, board = FakeDevice(), FakeBoard(state)
    app = DockApp(device=dev, board=board, heartbeat_s=0, log=lambda m: None)
    try:
        painted = app.refresh(board.state)
        assert painted == 14, f"the first paint sent {painted} faces"
        assert dev.flushes == 1, dev.log
        assert sorted(dev.images) == list(ALL_SLOTS), sorted(dev.images)
        assert [(w[0], w[1]) for w in dev.log if w[0] == "BAT"] == [("BAT", slot) for slot in ALL_SLOTS], dev.log
        assert dev.log[-1] == ("STP",) and dev.log.count(("STP",)) == 1
    finally:
        await app.stop()


async def test_a_state_push_after_the_first_paint_sends_only_what_changed():
    state = board_state(rows=many(3))
    dev, board = FakeDevice(), FakeBoard(state)
    app = DockApp(device=dev, board=board, heartbeat_s=0, log=lambda m: None)
    try:
        app.refresh(board.state)
        dev.log.clear()
        board.subscribe(app._state)
        board.cb(board_state(rows=[row(1), row(2, title="renamed"), row(3)]))
        assert [(w[0], w[1]) for w in dev.log if w[0] == "BAT"] == [("BAT", 12)], dev.log
        assert dev.log.count(("STP",)) == 1
        dev.log.clear()
        board.cb(board_state(rows=[row(1), row(2, title="renamed"), row(3)]))
        assert dev.log == [], "the same state painted again"
    finally:
        await app.stop()


async def test_the_glow_going_out_repaints_the_key_it_was_on():
    state = board_state(rows=many(3))
    dev, board = FakeDevice(), FakeBoard(state)
    app = DockApp(device=dev, board=board, heartbeat_s=0, clock=lambda: 100.0, log=lambda m: None)
    try:
        app.refresh(state)                                        # the first paint, and the app holds the state
        board.subscribe(app._state)
        dev.log.clear()
        app._handle(parse_report(KNOB_RIGHT))                   # the sessions cursor at row 2, glow up — and the
        # strip turns from the metrics page to the cursor's session, so its four zones (slots 1..4) go out too
        assert [(w[0], w[1]) for w in dev.log if w[0] == "BAT"] == [("BAT", z) for z in (1, 2, 3, 4, 13)], dev.log
        assert dev.log.count(("STP",)) == 1
        dev.log.clear()
        app.clock = lambda: 100.0 + CURSOR_SHOW_S + 1.0          # its time is up: the glow must go
        app._paint()                                              # …and the strip goes back to the metrics page
        assert [(w[0], w[1]) for w in dev.log if w[0] == "BAT"] == [("BAT", z) for z in (1, 2, 3, 4, 13)], dev.log
        assert dev.log.count(("STP",)) == 1
        dev.log.clear()
        app._paint()
        assert dev.log == [], "the glow's time out was painted twice"
    finally:
        await app.stop()


async def test_a_bottom_key_press_repaints_the_row_and_reaches_the_board():
    state = board_state(rows=many(3))
    dev, board = FakeDevice(), FakeBoard(state)
    app = DockApp(device=dev, board=board, heartbeat_s=0, clock=lambda: 100.0, log=lambda m: None)
    try:
        app.refresh(board.state)
        board.subscribe(app._state)
        app._handle(parse_report(report(0x08, 0x01)))            # the kill key, down
        assert board.seen == [{"cmd": "end"}]
        dev.log.clear()
        app._handle(parse_report(report(0x08, 0x00)))            # …and back up: nothing at all
        assert board.seen == [{"cmd": "end"}] and dev.log == []
    finally:
        await app.stop()


async def test_a_modal_paints_the_bottom_row_as_cancel_and_the_press_is_a_cancel():
    state = {**board_state(rows=many(3)), "modal": "picker"}
    dev, board = FakeDevice(), FakeBoard(state)
    app = DockApp(device=dev, board=board, heartbeat_s=0, clock=lambda: 100.0, log=lambda m: None)
    try:
        app.refresh(board.state)
        board.subscribe(app._state)
        assert sorted(dev.images) == list(ALL_SLOTS)
        assert [f.lines for f in bottom(app.faces)] == [("cancel",)] * ACTIONS, bottom(app.faces)
        app.faces[8] = DockFace(lines=("kill",), bg=END_BG)        # the plastic says something else
        dev.log.clear()
        app._paint()
        assert [(w[0], w[1]) for w in dev.log if w[0] == "BAT"] == [("BAT", 8)], dev.log
        assert dev.log.count(("STP",)) == 1, dev.log
        board.seen.clear()
        app._handle(parse_report(report(0x06, 0x01)))            # the restart key: the board answers it itself
        assert board.seen == [{"cmd": "cancel"}]
    finally:
        await app.stop()


async def test_a_confirm_paints_the_kill_key_as_the_yes_and_it_says_so_to_the_board():
    state = {**board_state(rows=many(3)), "modal": "confirm"}
    dev, board = FakeDevice(), FakeBoard(state)
    app = DockApp(device=dev, board=board, heartbeat_s=0, clock=lambda: 100.0, log=lambda m: None)
    try:
        app.refresh(board.state)
        board.subscribe(app._state)
        faces = bottom(app.faces)
        assert [f.lines for f in faces] == [("cancel",), ("cancel",), ("KILL", "✓"), ("cancel",), ("cancel",)]
        assert faces[2].bg == CONFIRM_BG and faces[1].bg == ACTION_BG
        board.seen.clear()
        app._handle(parse_report(report(KILL_CODE, 0x01)))        # the kill key: the confirm's yes
        assert board.seen == [{"cmd": "confirm", "yes": True}]
        board.seen.clear()
        app._handle(parse_report(report(BOTTOM_CODES[0], 0x01)))    # …while any other is still the cancel
        assert board.seen == [{"cmd": "cancel"}]
    finally:
        await app.stop()


async def test_the_app_follows_the_board_while_the_knob_is_on_the_actions_row():
    state = board_state(rows=many(3))
    dev, board = FakeDevice(), FakeBoard(state)
    app = DockApp(device=dev, board=board, heartbeat_s=0, clock=lambda: 100.0, log=lambda m: None)
    try:
        app.refresh(state)                                          # the first paint, and the app holds the state
        board.subscribe(app._state)
        app.layout.cursor_until = 99.0                              # the glow gone: the next press is the switch
        assert [w[0] for w in dev.log][-1] == "STP", dev.log          # …and the first paint really did go out
        app._handle(parse_report(KNOB_PRESS))
        assert app.layout.row == ACTIONS_ROW
        app._handle(parse_report(KNOB_RIGHT))                        # …and the glow is up on the actions row
        assert app.layout.action_cursor == 1
        board.cb(board_state(rows=many(4), selected_key="laptop/claude/4"))   # the board's highlight moves while…
        assert app.layout.cursor == 3 and app.layout.action_cursor == 1, \
            "the board's highlight moved a row's knob while the knob was on the other one"
        app.layout.cursor_until = 99.0                              # the glow gone again: this press switches the knob
        app._handle(parse_report(KNOB_PRESS))                    # …which brings it back to the sessions row
        assert app.layout.row == SESSIONS and app.layout.cursor == 4 and app.layout.offset == 0, \
            (app.layout.row, app.layout.cursor, app.layout.offset)
    finally:
        await app.stop()


# ----------------------------------------------------------------------------------------------------- helpers


def _switch_row(lay: DockLayout, state: dict, t: float = 20.0) -> DockLayout:
    """The knob over to the other row at ``t``, the glow gone by then so that the press is a switch and nothing else.
    Both rows keep their own position — that is what the test is for."""
    row, cursor, offset, action = lay.row, lay.cursor, lay.offset, lay.action_cursor
    lay.cursor_until = t - 1.0
    assert lay.on_input(state, 0x36, True, t) == [], "a switch sends nothing"
    assert (lay.row, lay.cursor, lay.offset, lay.action_cursor) == \
        (ACTIONS_ROW if row == SESSIONS else SESSIONS, cursor, offset, action), "switching rows moved a cursor"
    return lay