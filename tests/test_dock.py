"""`ctx dock`: the N4 Pro's session picker, as pure decisions, as bytes off a fake device, and against a fake board.

The layout is tested as data (`DockLayout` — no Pillow, no device, no board, and the clock handed in, so the glow's
CURSOR_SHOW_S window is a test too), the device as the exact bytes it was measured to want, and the app with a fake
device that records writes and can be made to fail like an unplugged one."""
from __future__ import annotations

import asyncio
import io
import os
from pathlib import Path

import pytest

from ctxswitch.client import dock
from ctxswitch.client.deck import DOT, SLOT_BG, _hex
from ctxswitch.client.dock import DockApp, DockFace, DockLayout, InputEvent, N4Pro, find_device, parse_report, render

pytestmark = pytest.mark.timeout(10)

def report(*tail: int) -> bytes:
    """One captured input report, byte for byte as `streamdock/capture2.log` has them: ``ACK\0\0OK\0\0`` and then
    the code and, when there is one, the state. A short report's trailing bytes simply aren't there."""
    return b"ACK\0\0OK\0\0" + bytes(tail)


ACK = b"ACK\0\0OK\0\0"                    # the nine bytes every input report opens with, as captured
KEY_DOWN = report(0x01, 0x01)          # key 0x01 down
KEY_UP = report(0x01, 0x00)             # …the same key, up
KNOB_RIGHT = report(0x71)               # knob 4 turned right: one report per detent, state byte absent
KNOB_LEFT = report(0x70)                # …left
KNOB_PRESS = report(0x36, 0x01)          # knob 4 pressed (the device never sends the release)
TOUCH = b"ACK\x00ARX\x00\x00\x00" + bytes((0x39, 0x00, 0x42))  # an ARX touch point: the tag where the capture has it
SWIPE = report(0x39)                    # a swipe
ACK0 = report(0x00, 0x00)               # the device acking our own write: code 0, nothing to do


def row(n: int, **kw) -> dict:
    r = {"n": n, "key": f"laptop/claude/{n}", "title": f"session {n}", "host": "laptop", "harness": "claude",
         "state": "busy", "visible": False, "selected": False, "pool_jobs": 0}
    return {**r, **kw}


NO_SELECTION = object()            # a state whose selected_key is absent: pass it, for "nothing highlighted"


def board_state(rows=None, selected_key=NO_SELECTION) -> dict:
    rows = rows if rows is not None else [row(1), row(2), row(3)]
    if selected_key is NO_SELECTION:
        selected_key = rows[-1]["key"]
    return {"proto": 1, "rows": rows, "slots": [r["key"] for r in rows], "selected_key": selected_key,
            "visible_key": next((r["key"] for r in rows if r.get("visible")), None), "modal": None, "options": [],
            "panels": {"gpu": False, "pool": False}}


def many(n: int = 8) -> list[dict]:
    return [row(i) for i in range(1, n + 1)]


# --------------------------------------------------------------------------- the device: the bytes it was told


def test_a_command_is_one_report_with_id_zero_padded_to_1025(tmp_path):
    wrote: list[bytes] = []
    d = _device(tmp_path, wrote)
    d.crt(b"DIS")
    assert wrote == [(bytes([0]) + b"CRT\0\0DIS").ljust(1025, b"\x00")]
    assert len(wrote[0]) == dock.REPORT and wrote[0][0] == 0


def test_init_wakes_it_sets_the_lights_turns_vibration_off_and_colours_knob_four(tmp_path):
    wrote: list[bytes] = []
    d = _device(tmp_path, wrote)
    d.init()
    payloads = [_payload(w) for w in wrote]
    assert payloads[0] == b"CRT\0\0DIS"
    assert payloads[1] == b"CRT\0\0LIG\0\0" + bytes((60,))
    assert payloads[2] == b"CRT\0\0QUCMD\x1f\x11\x00\xff\x00\x11"
    assert payloads[3] == b"CRT\0\0LBLIG" + bytes((10,))
    assert payloads[4] == b"CRT\0\0SETLB" + bytes.fromhex("000000") * 3 + bytes(_hex(dock.CURSOR))


def test_a_heartbeat_is_one_connect(tmp_path):
    wrote: list[bytes] = []
    _device(tmp_path, wrote).heartbeat()
    assert [_payload(w) for w in wrote] == [b"CRT\0\0CONNECT"]


def test_a_2500_byte_image_goes_as_a_bat_header_then_three_chunks(tmp_path):
    wrote: list[bytes] = []
    jpeg = bytes((i * 7) % 256 for i in range(2500))
    _device(tmp_path, wrote).send_image(13, jpeg)
    assert [_payload(w) for w in wrote[:1]] == [b"CRT\0\0BAT\0\0\x09\xc4\x0d"]     # 2500 high, low, slot 13
    chunks = [w[1:1025].rstrip(b"\0") for w in wrote[1:]]     # each report's payload, its zero padding stripped
    assert [len(c) for c in chunks] == [1024, 1024, 452]
    assert b"".join(chunks) == jpeg
    assert all(len(w) == 1025 and w[0] == 0 for w in wrote)


def test_flush_is_one_stp(tmp_path):
    wrote: list[bytes] = []
    _device(tmp_path, wrote).flush()
    assert [_payload(w) for w in wrote] == [b"CRT\0\0STP"]


def test_a_write_of_more_than_a_report_is_refused(tmp_path):
    wrote: list[bytes] = []
    d = _device(tmp_path, wrote)
    with pytest.raises(ValueError):
        d.write(b"x" * 1025)
    assert wrote == []


def _payload(report: bytes) -> bytes:
    """A report's payload, without its id byte or the zero padding."""
    return report[1:].rstrip(b"\0")


def _device(tmp_path: Path, wrote: list[bytes]) -> N4Pro:
    """An N4Pro on a real file descriptor — the one of a tmpfs file, never a /dev node — so `os.write` is the code
    under test and the reports land in a file to be read back."""
    path = tmp_path / "hidrawX"
    path.write_bytes(b"")
    d = N4Pro(sysfs=tmp_path)
    fd = os.open(path, os.O_RDWR)
    d.fd = fd
    d.path = str(path)
    real_write = N4Pro.write

    def record(payload: bytes) -> None:
        here = os.lseek(fd, 0, os.SEEK_CUR)          # where the next report will land
        real_write(d, payload)                       # the real os.write, under the real lock, to the real fd
        with open(path, "rb") as f:
            f.seek(here)
            wrote.append(f.read(1025))

    d.write = record
    return d


# ------------------------------------------------------------------------------ input reports, parsed as captured


@pytest.mark.parametrize("raw,code,state", [
    (KEY_DOWN, 0x01, 1), (KEY_UP, 0x01, 0), (KNOB_RIGHT, 0x71, 0), (KNOB_LEFT, 0x70, 0), (KNOB_PRESS, 0x36, 1),
    (SWIPE, 0x39, 0), (report(0x40), 0x40, 0), (report(0x0a, 0x01), 0x0a, 1),
])
def test_each_captured_report_is_its_event(raw, code, state):
    ev = parse_report(raw)
    assert ev is not None and ev.code == code and ev.state == state


@pytest.mark.parametrize("raw", [TOUCH, b"ACK\0\0OK\0\0\0\0\0\0", b"not an ack at all", b"", b"ACK", None])
def test_a_touch_point_an_ack_and_nonsense_are_not_events(raw):
    assert parse_report(raw) is None


# ----------------------------------------------------------------------------------------- device discovery


def _fake_sysfs(tmp_path: Path, nodes: dict[str, tuple[str, bytes]]) -> Path:
    root = tmp_path / "hidraw"
    for name, (hid_id, descriptor) in nodes.items():
        node = root / name
        (node / "device").mkdir(parents=True)
        (node / "device" / "uevent").write_text(f"DRIVER=hidraw\nHID_ID={hid_id}\nHID_NAME=N4\n")
        (node / "device" / "report_descriptor").write_bytes(descriptor)
    return root


def test_only_the_vendor_interface_is_chosen(tmp_path):
    root = _fake_sysfs(tmp_path, {
        "hidraw0": ("0003:00005548:00001023", b"\x06\xa1\xff\x15\x00"),            # the keyboard's descriptor
        "hidraw1": ("0003:00005548:00001023", b"\x06\xa0\xff\x09\x01\x15\x00"),    # the vendor one
        "hidraw2": ("0003:05ac:024f", b"\x06\xa0\xff\x00"),                          # some other device
    })
    assert Path(find_device(root)).name == "hidraw1"


def test_no_dock_is_none_and_a_missing_tree_is_none(tmp_path):
    assert find_device(_fake_sysfs(tmp_path, {})) is None
    assert find_device(tmp_path / "no-such-tree") is None


def test_the_image_slots_are_the_measured_ones():
    assert [dock.key_box(i)[1] for i in range(5)] == [11, 12, 13, 14, 15]      # top row, left to right
    assert [dock.key_box(i)[1] for i in range(5, 10)] == [6, 7, 8, 9, 10]     # bottom row
    assert [box[1] for box in dock.strip_boxes()] == [1, 2, 3, 4]
    assert dock.key_box(0)[0] == (56, 0, 112, 112) and dock.key_box(7)[0] == (296, 120, 112, 112)
    assert dock.strip_boxes()[3][0] == (528, 240, 176, 112)        # the strip sits below the two key rows
    assert dock.canvas_size() == (704, 352)


def test_every_crop_box_lies_inside_the_canvas():
    """All ten keys and all four strip zones. A box that overruns the canvas does not crop to what fits: PIL raises,
    so one bad box takes the whole repaint down with it."""
    canvas = dock.canvas_size()
    boxes = [(f"key {i}", dock.key_box(i)) for i in range(2 * dock.COLS)]
    boxes += [(f"zone {z}", (box, slot)) for z, (box, slot) in enumerate(dock.strip_boxes())]
    for name, (box, slot) in boxes:
        assert dock.inside_canvas(box, canvas), f"{name}'s box {box} overruns the {canvas} canvas"
        x, y, w, h = box
        assert (x + w <= canvas[0] and y + h <= canvas[1]), f"{name} runs off the canvas at {x + w}×{y + h}"


def test_the_canvas_is_the_key_block_centred_under_the_wider_strip():
    """592 px of keys in a 704 px canvas: 56 px of margin each side, the strip's four zones filling the width, and
    the strip a gutter below the keys."""
    w, h = dock.canvas_size()
    assert w == 704 and h == 352
    assert dock.key_x(0) == (w - dock.key_area()[0]) // 2 == 56
    assert [dock.key_x(i) for i in range(dock.COLS)] == [56, 176, 296, 416, 536]
    assert dock.key_area() == (592, 232) and dock.strip_y() == 240
    assert [box[0] for box in dock.key_box(5)[0:1]] == [56]         # the bottom row sits under the top one
    assert dock.key_box(5)[0][1] == 120
    assert [b for b, _ in dock.strip_boxes()] == [(0, 240, 176, 112), (176, 240, 176, 112),
                                                  (352, 240, 176, 112), (528, 240, 176, 112)]


def test_a_box_off_the_canvas_is_refused_rather_than_cropped_short():
    """The guard's own behaviour: an oversized box says which box and which canvas, instead of drawing a face on a
    smaller image than the layout asked for."""
    canvas = dock.plain_canvas(*dock.canvas_size())
    w, h = canvas.size
    over = [(w - 20, 0, 112, 112), (0, h - 20, 112, 112), (-20, 0, 112, 112), (0, -20, 112, 112)]
    for box in over:
        with pytest.raises(ValueError, match="not inside"):
            render(DockFace(lines=("x",), number=1), box, canvas)
    assert dock.inside_canvas((0, 0, 112, 112), (w, h)), "a box wholly on the canvas must be inside it"


# ------------------------------------------------------------------------------------- the layout: the cursor


def test_the_cursor_clamps_and_does_not_wrap():
    lay = DockLayout()
    state = board_state(rows=many(5))
    lay.move(3, state)
    lay.turn(-10, state)
    assert lay.cursor == 1
    lay.turn(-1, state)
    assert lay.cursor == 1, "the cursor wrapped past the first row"
    lay.turn(10, state)
    assert lay.cursor == 5
    lay.turn(1, state)
    assert lay.cursor == 5, "the cursor wrapped past the last row"


def test_the_window_always_shows_the_cursor_and_slides_by_one():
    lay = DockLayout()
    state = board_state(rows=many(8))
    for n in range(1, 9):
        lay.move(n, state)
        window = [r["n"] for r in lay.key_rows(state) if r]
        assert lay.cursor in window, f"row {lay.cursor} left the window"
    lay.move(1, state)
    assert lay.offset == 0
    seen = [lay.offset]
    for n in range(2, 9):
        lay.move(n, state)
        seen.append(lay.offset)
    assert seen == [0, 0, 0, 0, 0, 1, 2, 3], f"the window slid while the cursor was still in it: {seen}"
    lay.turn(-5, state)
    assert lay.cursor == 3 and lay.offset == 2        # five rows back, still inside the window: it never moved
    lay.turn(-5, state)
    assert lay.cursor == 1 and lay.offset == 0        # the cursor walked off the start: the window followed it down


def test_the_window_moves_only_when_the_cursor_leaves_it():
    """The rule, as the brief works it: rows 1..8, cursor 6 → offset 1; cursor 2 → still 1; cursor 1 → 0. The walk
    above holds the same points, one key-press at a time; this walks the offsets directly, both ways round."""
    lay = DockLayout()
    state = board_state(rows=many(8))
    lay.offset = 0
    lay.move(6, state)
    assert (lay.cursor, lay.offset) == (6, 1), "the cursor at row 6 left the window showing rows 1..5"
    lay.move(2, state)
    assert (lay.cursor, lay.offset) == (2, 1), "a cursor still inside the window slid it"
    lay.move(1, state)
    assert (lay.cursor, lay.offset) == (1, 0), "the cursor below the window was shown by moving it the least: one row"
    lay.move(6, state)
    assert (lay.cursor, lay.offset) == (6, 1), "the cursor above the window was shown by moving it the least: one row"
    lay.turn(+10, state)
    assert (lay.cursor, lay.offset) == (8, 3), "a knob turn past the last row moved the window past it"
    lay.turn(-10, state)
    assert (lay.cursor, lay.offset) == (1, 0), "a knob turn below the first row moved the window past it"


def test_the_cursor_follows_the_highlight_when_it_moves():
    lay = DockLayout()
    lay.follow(board_state(rows=many(6), selected_key="laptop/claude/4"))
    assert lay.cursor == 4
    lay.follow(board_state(rows=many(6), selected_key="laptop/claude/4"))
    assert lay.cursor == 4, "the same highlight moved the cursor again"
    lay.follow(board_state(rows=many(6), selected_key="laptop/claude/6"))
    assert lay.cursor == 6 and lay.offset == 1
    lay.follow(board_state(rows=many(6), selected_key="laptop/claude/2"))
    assert lay.cursor == 2 and lay.offset == 1, "the board's own highlight slid a window holding the cursor"
    lay.follow(board_state(rows=many(2), selected_key="laptop/claude/2"))
    assert lay.cursor == 2 and lay.offset == 0


def test_the_first_state_starts_on_the_selected_row_or_row_one():
    lay = DockLayout()
    lay.follow(board_state(rows=many(7), selected_key="laptop/claude/5"))
    assert lay.cursor == 5
    lay2 = DockLayout()
    lay2.follow(board_state(rows=many(7), selected_key=None))
    assert lay2.cursor == 1


def test_no_state_is_no_board_and_no_row():
    lay = DockLayout()
    lay.follow(None)
    assert lay.cursor == 1 and lay.offset == 0


def test_a_row_that_disappears_clamps_the_cursor():
    lay = DockLayout()
    lay.move(8, board_state(rows=many(8)))
    lay.follow(board_state(rows=many(3), selected_key=None))
    assert lay.cursor == 3 and lay.offset == 0


def test_the_window_never_shows_more_than_there_are():
    lay = DockLayout()
    lay.move(4, board_state(rows=many(8)))
    lay.follow(board_state(rows=many(3), selected_key=None))
    assert lay.offset == 0 and [r for r in lay.key_rows(board_state(rows=many(3))) if r]


# --------------------------------------------------------------------------------------- the layout: faces


def top_slots() -> list[int]:
    """The image slots of the top row's five keys, left to right — the window's five rows go out in this order."""
    return [dock.dock_slot(i) for i in range(dock.COLS)]


def bottom_slots() -> list[int]:
    """The image slots of the bottom row's five keys, left to right."""
    return [dock.dock_slot(i) for i in range(dock.STRIP, 2 * dock.COLS)]


def blank(face: DockFace) -> bool:
    """Whether a face says nothing at all: bare background, the board showing through the one key."""
    return face == DockFace()


def test_a_key_shows_its_number_title_dot_and_slot_colour():
    """Each top-row key wears its row's number, title, status dot and a solid fill of its slot colour, and the row in the main
    pane wears the white bar — on the slot that key goes to, not on a 0..9 index. The keys past the last row are
    planned too, as blank faces: a key the plan leaves out would stay on the plastic from the last paint."""
    state = board_state(rows=[row(1, visible=True), row(2, state="waiting"), row(3)])
    lay = DockLayout()
    lay.follow(state)
    faces = lay.plan(state)
    slots = top_slots()
    for i, r in enumerate(state["rows"]):
        face = faces[slots[i]]
        assert face.number == r["n"] and face.lines == (f"session {r['n']}",)
        assert face.dot == DOT[r["state"]]
        assert face.bg == SLOT_BG[(r["n"] - 1) % len(SLOT_BG)] and face.accent is None
    assert faces[slots[0]].top_bar and not faces[1].top_bar
    for slot in slots[len(state["rows"]):]:
        assert blank(faces[slot]), "a key with no row should show only the background"


def test_the_cursors_key_wears_the_cursor_and_no_others_do():
    """The dock cursor is one row, so one key wears the cursor and no other does — and it is the slot the cursor's
    row goes to. With no `t` the clock isn't in hand, so the glow shows whatever the cursor is."""
    state = board_state(rows=many(7), selected_key="laptop/claude/3")
    lay = DockLayout()
    lay.follow(state)
    faces = lay.plan(state)
    assert lay.cursor == 3
    assert [slot for slot in top_slots() if faces[slot].cursor] == [dock.dock_slot(2)]


def test_the_strip_shows_the_cursors_row_or_no_board():
    state = board_state(rows=many(7), selected_key="laptop/claude/3")
    lay = DockLayout()
    lay.follow(state)
    strip = lay.strip(state)
    assert strip.lines == ("3 · session 3",) and strip.small == ("laptop · busy",)
    assert lay.strip(None) == DockFace(lines=("no board",), dim=True)


def test_a_blank_board_leaves_the_top_row_blank_but_keeps_the_docks_own_keys():
    """With no board there are no rows to show, but every slot is still planned — the dock shows all ten keys either
    way. The top row goes blank; the bottom row still wears the board's commands and the strip says so."""
    lay = DockLayout()
    faces = lay.plan(None)
    assert sorted(faces) == sorted(top_slots() + bottom_slots() + [slot for _box, slot in dock.strip_boxes()])
    assert all(blank(faces[slot]) for slot in top_slots()), "a top-row key showed something with no board"
    assert [faces[slot].lines[0] for slot in bottom_slots()] == list(dock.ACTION_LABELS)
    assert all(faces[slot].lines == ("no board",) and faces[slot].dim for slot in (1, 2, 3, 4))


# --------------------------------------------------------------------------------------- the layout: presses


def test_turning_knob_four_moves_the_cursor_and_selects():
    """What the hardware taught us (e1e9db6): a turn moves the cursor one row AND moves the board's highlight with
    it (`select`), so turning is how each session's status is looked at on the board. At either end — clamped, no
    move — the turn sends nothing."""
    lay = DockLayout()
    state = board_state(rows=many(5))
    assert lay.on_input(state, 0x71, True, 0.0) == [{"cmd": "select", "n": 2}]
    assert lay.cursor == 2
    assert lay.on_input(state, 0x70, True, 0.1) == [{"cmd": "select", "n": 1}]
    assert lay.cursor == 1
    assert lay.on_input(state, 0x70, True, 0.2) == [], "a turn clamped at the first row must not select row 1 again"
    assert lay.on_input(state, 0x71, True, 0.3) == [{"cmd": "select", "n": 2}]
    lay.turn(10, state)
    assert lay.cursor == 5
    assert lay.on_input(state, 0x71, True, 0.4) == [], "a turn clamped at the last row must not select row 5 again"


def test_a_turn_reported_with_state_zero_moves_the_cursor_and_selects():
    """Measured on the device: a turn's report carries state 0 (the state byte is absent — `KNOB_RIGHT`/`KNOB_LEFT`),
    which parses as "not pressed". The layout must still treat it as a turn, not a release: it moves the cursor and
    sends the `select`. A real release — `state == 1` on any other code — still sends nothing."""
    lay = DockLayout()
    state = board_state(rows=many(5))
    ev = parse_report(KNOB_RIGHT)
    assert ev.state == 0, "the captured turn report must parse as state 0"
    assert lay.on_input(state, ev.code, ev.state == 1, 1.0) == [{"cmd": "select", "n": 2}]
    assert lay.cursor == 2
    ev = parse_report(KNOB_LEFT)
    assert lay.on_input(state, ev.code, ev.state == 1, 1.1) == [{"cmd": "select", "n": 1}]
    assert lay.cursor == 1
    assert lay.on_input(state, parse_report(KEY_UP).code, False, 1.2) == [], "a key's release sends nothing"


def test_a_lit_press_swaps_the_cursor_row_in_at_once():
    """A press (0x36) with the glow still up sends `slot` for the row the knob points at: the turn is what moved the
    cursor and lit the glow, so the press acts on it. The device never sends the release, and a release would send
    nothing anyway."""
    lay = DockLayout()
    state = board_state(rows=many(5), selected_key="laptop/claude/2")
    lay.follow(state)
    assert lay.cursor == 2
    lay.on_input(state, 0x71, True, 10.0)                     # one detent: the cursor walks on, the glow lights
    assert lay.cursor == 3 and lay.on_input(state, 0x36, True, 10.1) == [{"cmd": "slot", "n": 3}]
    assert lay.on_input(state, 0x36, False, 10.2) == [], "the device's release must not fire again"


def test_a_press_swaps_its_own_cursor_row_whenever_it_comes():
    """No time window changes what a press sends, and no press is remembered: each one sends `slot` for wherever the
    cursor points when it lands — a detent between them or a long gap alike. Once the glow has gone out the press
    stops acting and moves the knob to the other row, and the one after that — lit again by its own touch — acts
    there."""
    lay = DockLayout()
    state = board_state(rows=many(5))
    assert lay.on_input(state, 0x71, True, 10.0) == [{"cmd": "select", "n": 2}]    # a turn lights the glow, row 2
    assert lay.on_input(state, 0x36, True, 10.1) == [{"cmd": "slot", "n": 2}]
    lay.on_input(state, 0x71, True, 10.2)                     # one detent right: the cursor walks to row 3
    assert lay.on_input(state, 0x36, True, 10.3) == [{"cmd": "slot", "n": 3}]      # no window: the same as a fast pair
    lay.on_input(state, 0x71, True, 20.0)
    assert lay.on_input(state, 0x36, True, 20.1) == [{"cmd": "slot", "n": 4}]      # far apart: the same again
    assert lay.on_input(state, 0x36, True, 30.0) == [], \
        "the glow had gone out after CURSOR_SHOW_S: that press must move the knob over, not act"
    assert lay.row == dock.ACTIONS_ROW
    assert lay.on_input(state, 0x36, True, 30.1) == [{"cmd": dock.ACTION_CMDS[0]}], \
        "a press lit by its own touch must act on the row the knob now points at"


def test_a_press_with_the_glow_out_moves_the_knob_to_the_other_row():
    """The knob always points at one of the two rows. A press with the glow gone sends nothing at all and turns the
    knob over, lighting the glow on the row it lands on; a press with the glow up acts on that row and leaves the knob
    where it is."""
    lay = DockLayout()
    state = board_state(rows=many(5), selected_key="laptop/claude/1")
    lay.follow(state)
    assert lay.row == dock.SESSIONS
    assert lay.on_input(state, 0x36, True, 0.0) == [], "the press with no glow up must send nothing"
    assert lay.row == dock.ACTIONS_ROW, "the press must have moved the knob over to the actions row"
    assert lay.on_input(state, 0x71, True, 1.0) == [], "a turn on the actions row sends the board nothing at all"
    assert [s for s, f in lay.plan(state, 1.1).items() if f.cursor] == [bottom_slots()[1]], \
        "the glow must be on the action the knob walked to, on the row it points at"
    assert lay.on_input(state, 0x36, True, 1.1) == [{"cmd": dock.ACTION_CMDS[lay.action_cursor]}], \
        "a lit press must act there"
    assert lay.row == dock.ACTIONS_ROW, "acting must leave the knob on the row it acted on"
    assert lay.on_input(state, 0x36, True, 50.0) == [], "and with the glow out again, the knob moves back over"
    assert lay.row == dock.SESSIONS and lay.cursor == 1, "coming back must leave the sessions' own cursor alone"


def test_the_glow_shows_only_for_cursor_show_s_after_the_knob_was_touched():
    """The cursor's glow hides the key's own status, so it shows only for CURSOR_SHOW_S after the knob was last turned
    or pressed, and only on the row the knob points at. `plan` with an injected `t` marks that one face only while
    t < cursor_until; with no `t` it always shows. Each touch of the knob — turn or press — starts the window over."""
    lay = DockLayout()
    state = board_state(rows=many(5), selected_key=None)     # nothing highlighted: the follow leaves the cursor on 1
    lay.follow(state)
    assert lay.on_input(state, 0x71, True, 10.0) == [{"cmd": "select", "n": 2}]   # cursor on row 2
    slot = dock.dock_slot(lay.cursor - 1)                   # …so its key is one along the top row from the first
    assert lay.plan(state, 12.9)[slot].cursor, "the glow went out before CURSOR_SHOW_S was up"
    assert not lay.plan(state, 13.0)[slot].cursor, "the glow outlasted CURSOR_SHOW_S"
    assert lay.plan(state)[slot].cursor, "with no t the glow must always show"
    assert lay.on_input(state, 0x36, True, 11.5) == [{"cmd": "slot", "n": 2}]     # a lit press, still the same row
    assert lay.plan(state, 14.4)[slot].cursor and not lay.plan(state, 14.5)[slot].cursor, \
        "a press must start the window over, from where it landed"
    assert lay.on_input(state, 0x71, True, 20.0) == [{"cmd": "select", "n": 3}]   # a turn restarts it too
    walked = dock.dock_slot(lay.cursor - 1)                  # …and the cursor walked on, so a different key glows
    assert lay.plan(state, 22.9)[walked].cursor, "the glow went out before the turn's CURSOR_SHOW_S was up"
    assert not lay.plan(state, 23.0)[walked].cursor
    fresh = board_state(rows=many(5), selected_key="laptop/claude/3")   # a second layout, its board on row 3
    lay2 = DockLayout()
    lay2.follow(fresh)
    assert not lay2.plan(fresh, 0.0)[dock.dock_slot(2)].cursor, "a cursor the knob never touched must not glow"
    assert lay2.plan(fresh)[dock.dock_slot(2)].cursor, "with no t the glow must always show, even before any touch"


def test_the_glow_is_on_the_row_the_knob_points_at_and_nowhere_else():
    """The knob points at one of the two rows, and only that row's pointed-at key wears the glow: while it is on the
    sessions row the cursor's key does and the actions' don't, and after the knob moves over it is the other way
    round. Once the glow's time is up, no key wears it on either row."""
    lay = DockLayout()
    state = board_state(rows=many(5), selected_key="laptop/claude/1")
    lay.follow(state)
    assert lay.on_input(state, 0x71, True, 0.0) == [{"cmd": "select", "n": 2}]
    assert [s for s, f in lay.plan(state, 1.0).items() if f.cursor] == [dock.dock_slot(1)]
    lay.on_input(state, 0x36, True, 10.0)                     # the glow out: this press moves the knob over
    assert lay.row == dock.ACTIONS_ROW
    assert [s for s, f in lay.plan(state, 10.1).items() if f.cursor] == [dock.dock_slot(dock.STRIP)], \
        "the glow stayed on the row the knob has left"
    assert not lay.plan(state, 10.1)[dock.dock_slot(1)].cursor, "the sessions' cursor still wore the glow"
    assert not any(f.cursor for f in lay.plan(state, 10.0 + dock.CURSOR_SHOW_S).values()), \
        "the glow outlasted CURSOR_SHOW_S"


def test_follow_does_not_snap_back_a_turn_when_the_same_state_is_pushed_again():
    """The board pushes its state again after every turn, and the turn moved the board's own highlight — so the
    follow must compare the state's selected_key with the one before it, not with the cursor: the same highlight
    pushed again leaves the cursor where the turn put it."""
    lay = DockLayout()
    lay.follow(board_state(rows=many(6), selected_key="laptop/claude/2"))
    assert lay.cursor == 2
    assert lay.on_input(board_state(rows=many(6), selected_key="laptop/claude/2"), 0x71, True, 1.0) == \
        [{"cmd": "select", "n": 3}]                            # the turn takes the cursor on
    assert lay.cursor == 3
    same = board_state(rows=many(6), selected_key="laptop/claude/2")   # the board's push: the same highlight as before
    lay.follow(same)
    assert lay.cursor == 3, "the board's push snapped the cursor back to its highlight"
    lay.follow(board_state(rows=many(6), selected_key="laptop/claude/4"))   # a highlight that did move: followed
    assert lay.cursor == 4
    lay.follow(board_state(rows=many(6), selected_key="laptop/claude/4"))
    assert lay.cursor == 4, "the same new highlight pushed again moved the cursor"


def test_a_top_row_key_swaps_its_row_and_moves_the_cursor():
    lay = DockLayout()
    state = board_state(rows=many(8))
    lay.follow(state)
    lay.move(1, state)
    lay.offset = 0
    assert lay.on_input(state, 0x03, True, 0.0) == [{"cmd": "slot", "n": 3}]
    assert lay.cursor == 3
    assert lay.on_input(state, 0x03, False, 0.0) == [], "a release sends nothing"
    lay.move(1, state)
    assert lay.on_input(state, 0x01, True, 1.0) == [{"cmd": "slot", "n": 1}]


def test_a_key_off_the_end_of_the_window_sends_nothing():
    lay = DockLayout()
    state = board_state(rows=many(2))
    assert lay.on_input(state, 0x04, True, 0.0) == []
    assert lay.cursor == 1


@pytest.mark.parametrize("code", [0x40, 0x41, 0x42, 0x43, 0x38, 0x39, 0xa0, 0x37, 0x35, 0x33])
def test_the_strip_other_knobs_and_swipes_are_parsed_and_do_nothing(code):
    lay = DockLayout()
    state = board_state(rows=many(5))
    before = lay.cursor, lay.offset
    assert lay.on_input(state, code, True, 0.0) == []
    assert (lay.cursor, lay.offset) == before


def test_no_board_means_no_requests():
    lay = DockLayout()
    assert lay.on_input(None, 0x01, True, 0.0) == []
    assert lay.on_input(None, 0x36, True, 0.0) == []
    assert lay.on_input(None, 0x71, True, 0.0) == []
    assert lay.cursor == 1


# -------------------------------------------------------------------------------------------------- the app


class FakeBoard:
    """The board as the app sees it: a state, and every request it was sent."""

    def __init__(self, state=None):
        self.state = state
        self.seen: list[dict] = []
        self.cb = None

    def subscribe(self, callback, loop=None) -> None:
        self.cb = callback

    def request(self, cmd, **fields) -> dict:
        self.seen.append({"cmd": cmd, **fields})
        return {"ok": True}


class FakeDevice:
    """The dock as the app sees it: what it was told to do, in order, and a write that can fail like an unplug."""

    def __init__(self, fail_after=None):
        self.log: list[tuple] = []
        self.fail_after = fail_after
        self.writes = 0
        self.closed = False
        self.images: dict[int, bytes] = {}
        self.flushes = 0
        self.in_flight = 0
        self.overlapped = False

    def alive(self) -> bool:
        return not self.closed

    def init(self) -> None:
        self.log.append(("init",))

    def heartbeat(self) -> None:
        self._write(("CONNECT",))

    def send_image(self, slot, jpeg) -> None:
        self._write(("BAT", slot, len(jpeg)))
        self.images[slot] = jpeg

    def flush(self) -> None:
        self._write(("STP",))
        self.flushes += 1

    def close(self) -> None:
        self.closed = True

    def _write(self, what) -> None:
        self.writes += 1
        self.in_flight += 1
        if self.log and self.log[-1][0] == "image" and self.log[-1][1] == "open":
            self.overlapped = True                    # a write inside an image's reports: the lock's whole point
        if self.fail_after is not None and self.writes > self.fail_after:
            self.in_flight -= 1
            raise OSError(19, "No such device")
        self.log.append(what)
        self.in_flight -= 1


async def test_the_first_paint_sends_every_key_and_one_stp():
    """Every slot is painted on the first pass, whether or not there is a board behind it: the dock shows all ten keys
    and all four strip zones either way, and one the first paint leaves out keeps whatever the last process put there.
    One STP closes the batch."""
    dev, board = FakeDevice(), FakeBoard(board_state(rows=many(3)))
    app = DockApp(device=dev, board=board, heartbeat_s=0, log=lambda m: None)
    try:
        painted = app.refresh(board.state)
        every = sorted(top_slots() + bottom_slots() + [slot for _box, slot in dock.strip_boxes()])
        assert painted == len(every) == 14, f"the first paint sent {painted} faces, not the dock's {len(every)}"
        assert dev.flushes == 1 and dev.writes == 14 + 1, dev.log             # one STP closes the batch
        assert sorted(dev.images) == every
    finally:
        await app.stop()


async def test_a_change_to_one_row_repaints_only_that_row():
    """A pushed state repaints only the slots whose face changed — and a slot that did not change is not sent again,
    so a rename on one row is one image and one STP, not the dock's whole face."""
    state = board_state(rows=many(3))
    dev, board = FakeDevice(), FakeBoard(state)
    app = DockApp(device=dev, board=board, heartbeat_s=0, log=lambda m: None)
    try:
        app.start()
        assert len(dev.images) == 14, dev.log
        dev.log.clear()
        board.cb(board_state(rows=[row(1), row(2, title="renamed"), row(3)]))
        assert [w[1] for w in dev.log if w[0] == "BAT"] == [dock.dock_slot(1)], dev.log    # one image, the row renamed
        assert dev.log.count(("STP",)) == 1 and len(dev.log) == 2, dev.log                 # and one STP to show it
        dev.log.clear()
        board.cb(board_state(rows=[row(1), row(2, title="renamed"), row(3)]))
        assert dev.log == [], "the same state painted again"
    finally:
        await app.stop()


async def test_a_heartbeat_writes_connect_and_never_lands_inside_an_image():
    state = board_state(rows=many(3))
    dev, board = FakeDevice(), FakeBoard(state)
    app = DockApp(device=dev, board=board, heartbeat_s=0.02, log=lambda m: None)
    try:
        app.refresh(state)
        dev.log.clear()
        app._call(dev.heartbeat)
        app._call(dev.heartbeat)
        assert [w[0] for w in dev.log] == ["CONNECT", "CONNECT"]
        assert dev.overlapped is False, "a heartbeat landed inside an image's reports"
    finally:
        await app.stop()


async def test_a_press_becomes_a_request_and_moves_the_cursor():
    """A turn is `select` for the row it walked to — that is how turning looks at each session on the board — and the
    press that follows, still within CURSOR_SHOW_S, is `slot` for the same row: one turn, one press, the cursor moved
    and its row swapped in. A release does neither."""
    state = board_state(rows=many(6), selected_key="laptop/claude/1")
    dev, board = FakeDevice(), FakeBoard(state)
    app = DockApp(device=dev, board=board, heartbeat_s=0, clock=lambda: 100.0, log=lambda m: None)
    try:
        app.refresh(state)
        app._handle(parse_report(KNOB_RIGHT))
        assert board.seen == [{"cmd": "select", "n": 2}] and app.layout.cursor == 2
        app._handle(parse_report(KNOB_PRESS))
        assert board.seen == [{"cmd": "select", "n": 2}, {"cmd": "slot", "n": 2}], board.seen
        dev.log.clear()
        app._handle(parse_report(KEY_UP))
        assert board.seen[-1] == {"cmd": "slot", "n": 2} and dev.log == [], "a release did something"
    finally:
        await app.stop()


async def test_loss_then_return_reinits_and_repaints():
    """A dock that goes is dropped once, and a dock that turns up is taken up in full: re-inited, and every face sent
    again from the state the app holds — the plastic shows what the last process painted, not what our cache thinks
    is still there, so the take-up clears the cache rather than repainting the keys that changed."""
    state = board_state(rows=many(4), selected_key="laptop/claude/4")
    dev, board = FakeDevice(), FakeBoard(state)
    gone = FakeDevice()                                 # start's paint: four keys, the strip's four zones, one STP
    app = DockApp(device=gone, board=board, heartbeat_s=0, open_device=lambda: dev, poll_s=0.01,
                  log=lambda m: None)
    try:
        app.start()
        every = sorted(top_slots() + bottom_slots() + [slot for _box, slot in dock.strip_boxes()])
        assert app.device is gone and gone.flushes == 1 and sorted(gone.images) == every, gone.log
        gone.fail_after = 0                              # …then the handle dies under the next thing that writes to it
        app.press(0x01)                                 # a top-row key: it swaps its row in and repaints first, so the
        assert app.device is None and gone.closed       # repaint is the write that finds the handle gone
        app._take_device(dev)                           # what the poll does when one turns up
        assert app.device is dev and not dev.closed
        assert ("init",) in dev.log, dev.log
        assert dev.flushes == 1
        assert sorted(w[1] for w in dev.log if w[0] == "BAT") == every, dev.log
        assert dev.log.count(("STP",)) == 1, dev.log       # every slot again, not only the ones that changed — the
                                                           # plastic shows what the last process painted — in one batch
        assert app.faces, "a returning dock was not repainted from the state held"
    finally:
        await app.stop()


async def test_a_gone_device_is_said_once_and_presses_send_nothing():
    state = board_state(rows=many(4))
    gone = FakeDevice(fail_after=2)
    board = FakeBoard(state)
    said: list[str] = []
    app = DockApp(device=gone, board=board, heartbeat_s=0, log=said.append, open_device=lambda: None, poll_s=10)
    try:
        app.refresh(state)
        for _ in range(5):
            app._call(gone.heartbeat)
            app.press(0x36)
        assert sum(1 for line in said if "gone" in line) == 1, said
        assert board.seen == [], f"a press with no device reached the board: {board.seen}"
    finally:
        await app.stop()


async def test_no_device_paints_nothing_and_says_nothing():
    board = FakeBoard(board_state(rows=many(3)))
    said: list[str] = []
    app = DockApp(device=None, board=board, heartbeat_s=0, log=said.append, open_device=lambda: None)
    try:
        assert app.refresh(board.state) == 0 and app.faces == {}
        app.press(0x01)
        assert said == [] and board.seen == []
    finally:
        await app.stop()


async def test_the_poll_takes_a_device_that_turns_up_and_drops_one_that_leaves(tmp_path):
    board = FakeBoard(board_state(rows=many(3)))
    said: list[str] = []
    dev = FakeDevice()
    app = DockApp(device=None, board=board, heartbeat_s=0, log=said.append, open_device=lambda: dev, poll_s=0.01)
    try:
        app.start()                                     # start is what arms the poll: nothing looks for a dock before it
        await _until("the dock to be taken up", lambda: app.device is dev)
        assert dev.flushes >= 1 and app.faces
        dev.close()                                     # the node leaves the bus under the app: nothing says, so the poll
        app._device_poll()                             # must — the poll asks the device whether it is still there
        assert app.device is None and dev.closed
        app._device_poll()                              # …and with no device it looks for one again
        assert app.device is dev
    finally:
        await app.stop()


async def _until(what, cond, timeout=5.0):
    """Wait for something the event loop has to do — a poll, a paint — and say what it was when it doesn't happen.
    Never longer than `timeout`: the loop's own clock, and never a sleep that outlasts the test."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not cond():
        if loop.time() > deadline:
            pytest.fail(f"timed out after {timeout}s waiting for {what}")
        await asyncio.sleep(0.005)


# ------------------------------------------------------------------------------------------------- rendering


def test_a_key_is_112_square_jpeg_rotated_180(tmp_path):
    canvas = dock.plain_canvas(*dock.canvas_size())
    face = DockFace(lines=("north",), number=1, dot=DOT["busy"], bg=SLOT_BG[0], top_bar=True)
    jpeg = render(face, dock.key_box(0)[0], canvas)
    assert jpeg[:2] == b"\xff\xd8", "not a JPEG"
    from PIL import Image
    img = Image.open(io.BytesIO(jpeg))
    assert img.size == (112, 112)
    # The number is drawn top-left on the face, so it comes back bottom-right: the device shows it the right way up.
    # The white top bar spans the whole width and lands along the bottom edge once flipped, so it puts 255 in both
    # halves and any "brightest pixel" comparison ties — the number's own glyph is what has to be counted.
    left = _ink(img.crop((0, 0, 56, 107)))
    right = _ink(img.crop((56, 0, 112, 107)))
    assert right > left, f"the number is not in the flipped half: {right} bright px right, {left} left"
    assert _brightest(img) == 255, "the white is gone from the key"


def test_a_plain_canvas_is_canvas_size_and_all_black():
    """The background is the Stream Deck's own: plain black, the size the crop boxes are cropped from."""
    w, h = dock.canvas_size()
    img = dock.plain_canvas(w, h)
    assert img.size == (w, h)
    assert set(img.getdata()) == {(0, 0, 0)}, "the canvas is not plain black"


def test_a_blank_key_renders_black():
    """A key with nothing on it is the canvas showing through: black, not a colour of its own."""
    from PIL import Image
    img = Image.open(io.BytesIO(render(DockFace(), dock.key_box(0)[0],
                                       dock.plain_canvas(*dock.canvas_size()))))
    assert max(sum(p) for p in img.convert("RGB").getdata()) < 30, "a blank key is not (near) black"


def test_a_face_draws_over_the_background_without_the_background_being_flat():
    canvas = dock.plain_canvas(*dock.canvas_size())
    face = render(DockFace(lines=("hello",)), dock.key_box(0)[0], canvas)
    assert len(face) > 500, f"an empty-looking key: {len(face)} bytes"
    blank = render(DockFace(), dock.key_box(0)[0], canvas)
    assert blank != face


def _ink(img) -> int:
    """How many of an image's pixels are white text rather than background: all three channels near-white. The board
    behind the text is dark green and the lit traces are green too, so nothing here but the text counts."""
    px = img.convert("RGB").load()
    return sum(1 for y in range(img.height) for x in range(img.width) if min(px[x, y]) > 200)


def _brightest(img) -> int:
    """The brightest pixel in an image, as a single number. Grayscale yields plain ints and RGB yields triples, so
    this sums whatever each sample is — one int for "L", the three channels for "RGB"."""
    return max(sum(p) if isinstance(p, tuple) else p for p in img.convert("L").getdata())