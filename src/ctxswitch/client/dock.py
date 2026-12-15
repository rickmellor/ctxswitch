"""``ctx dock`` — a VSDinside "Stream Dock" N4 Pro as a session picker for the board.

The board (`ctx tui`) listens on a unix socket (PROTOCOL.md: NDJSON, one object per line), exactly as ``ctx deck``
talks to it: this module borrows that client, the state shape and the palette from `deck.py` rather than repeating
them. The dock is a different piece of plastic — ten keys in 5×2, a four-zone touch strip and four knobs, over USB
with the CRT protocol rather than StreamDeck's own — and this first piece uses only part of it: the session picker.

The top row of five keys is a window of five consecutive board rows. Each key says the row's number and title, wears
a status dot and a white bar when the row is in the main pane, and is a solid fill of the row's slot colour — the keys
are plain solid colours, as the Stream Deck's are, over a canvas that is plain black everywhere else. The *dock cursor*
is the row the dock is pointing at: its key wears a bright green border for a few seconds after the knob is touched,
knob 4 moves it one row at a time and the board's highlight with it (`select`, so turning shows each session's status
on the board), and a press swaps that row into the main pane (`slot`).
Pressing a top-row key swaps that row in and points the cursor at it, and the cursor follows the board when the board
moves the highlight itself. The window holds still until the cursor walks out of it — `window_offset` is the one rule,
and every path that moves the cursor goes through it.

The bottom row is the board's commands — restart, new, kill, detach, exchange — over the same board, in the MK.2's
colours, and while the board has a modal up every one of them is `cancel` (the kill key saying "KILL ✓" under a
confirm). Knob 4 always points at one of the two rows: a turn moves that row's cursor, and a press either acts on the
row it points at or, once its glow has gone out, points it at the other row — so a second press activates there.

Everything that decides *what a key looks like*, *where the window is* and *what a press sends* lives in
`DockLayout`, which needs neither Pillow nor a device nor a board — and takes the clock as an argument, so the
double-press timing is a test. `render` and `DockApp` only carry it out, over `plain_canvas`'s one black background.

The device can leave, and WSL drops a USB device once in a while: an unplug is a state to wait in, not one to exit on.
`N4Pro` owns the hidraw handle — one lock around writes, so a heartbeat can never land inside an image's reports, and
a reader thread that hands every input report to the loop. The app treats a write or read error as the device being
gone: it says so once, closes the handle, looks again every `DEVICE_POLL_S`, and on return re-inits and repaints from
the state it already holds.
"""
from __future__ import annotations

import argparse
import asyncio
import io
import os
import signal
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from ctxswitch.client.deck import (ACTION_BG, CONFIRM_BG, DOT, END_BG, SLOT_BG, BoardClient, _font, _hex, _request,
                                   _wrap, sock_path)

KEY_W = 112                          # an N4 Pro key, in pixels
KEY_H = 112
STRIP_W = 176                        # …and each strip zone, four of which the dock reads as one 704×112 face
STRIP_H = 112
GUTTER = 8                           # the gutter between keys, on the one canvas the background is drawn over
COLS = 5                             # the top row: five keys, five rows on show
STRIP = 5                            # the strip's place among the keys in the layout's own indices (see `key_box`)
KEYS = 2 * COLS                      # …and all ten of them: the bottom row is indices 5..9, slots 6..10
ACTIONS = 5                          # the bottom row is five keys, left to right
SESSIONS, ACTIONS_ROW = "sessions", "actions"     # the two rows knob 4 points at
REPORT = 1025                        # every write: report id 0x00 + payload, padded to 1024 bytes of payload
CHUNK = 1024                         # an image rides in 1024-byte reports
CURSOR_SHOW_S = 3.0              # the cursor's glow is shown this long after the knob was last touched (the operator:
                                 # it hides the key's own status otherwise)
HEARTBEAT_S = 5.0                    # the device drops off USB about 50 s after the host goes quiet
DEVICE_POLL_S = 2.0                  # how often to look for one after it is gone
METRICS_S = 2.0                      # how often the hub is asked for the CPU/GPU body the strip shows
KNOB1_LEFT, KNOB1_RIGHT = 0xa0, 0xa1      # knob 1's turns: one metrics page back / forward
KNOB1_PRESS = 0x37                        # knob 1's press: back to the summary page
BRIGHTNESS = 60                      # key light on connect
DIAL_BRIGHTNESS = 10                 # …and the dial LEDs, which are too bright at 25 % (measured)
CURSOR = "#00ff66"                   # the dock cursor's border, and knob 4's LED
VENDOR_ID, PRODUCT_ID = "00005548", "00001023"
VENDOR_BUS = "0003"                           # the USB bus number hidraw reports: HID_ID is bus:vendor:product
VENDOR_DESCRIPTOR = b"\x06\xa0\xff"           # the vendor interface's report descriptor opens with this; the
                                               # keyboard's does not, and that node is silent anyway
JPEG_QUALITY = 90
BLACK = "#000000"                    # the canvas, and everything drawn plain over it
WHITE = "#ffffff"


@dataclass
class DockFace:
    """Everything needed to paint one key or zone — and everything a test wants to know about it."""
    lines: tuple[str, ...] = ()       # the text, big to small
    small: tuple[str, ...] = ()
    number: int | None = None         # the row number, drawn big
    dot: str | None = None
    accent: str | None = None          # the row's slot colour, as a thin bar along the bottom
    top_bar: bool = False              # the row is in the main pane
    cursor: bool = False               # the dock is pointing at this row
    dim: bool = False
    bg: str | None = None             # an action key's own background, over the board: grey, or the MK.2's red


# ------------------------------------------------------------------------------------------ the layout table


ACTION_CMDS = ("start", "new", "end", "detach", "exchange")     # the bottom row, left to right — the MK.2's commands
ACTION_LABELS = ("restart", "new", "kill", "detach", "exchange")   # …and what the keys say, the MK.2's words
START_SESSIONS, START_HARNESS = "sessions", "harness"      # the two steps of the restart page, as the dock walks it
START_BUTTONS = {START_SESSIONS: ("host", "cancel", "next"), START_HARNESS: ("cancel", "launch")}   # its bottom row
ACTION_CODES = tuple(range(0x06, 0x06 + ACTIONS))           # their input codes: the bottom row, left to right
KILL_CODE = 0x08                                           # the key that says "KILL ✓" while a confirm is up
ACTION_KEY_BG = (ACTION_BG, ACTION_BG, END_BG, END_BG, ACTION_BG)    # kill and detach wear the MK.2's red END_BG


def clamp_row(n: int, n_rows: int) -> int:
    """The cursor after a move: row ``n`` pulled back inside 1..n_rows, and 1 when there are no rows at all. No
    wrap: turning knob 4 left on row 1 stays on row 1."""
    return min(max(1, int(n)), max(1, int(n_rows)))


def window_offset(offset: int, cursor: int, n_rows: int) -> int:
    """The window offset after the cursor moved to ``cursor``. The window shows rows ``offset + 1 .. offset + COLS``;
    after *any* cursor change — a knob turn, a top-row key, the board's highlight, rows shrinking — the offset moves
    only when the cursor has left the window, and then by the least amount that brings it back: below the window,
    ``offset = cursor - 1``; above it, ``offset = cursor - COLS``. Whatever the offset then is, it is held inside
    ``0 .. max(0, n_rows - COLS)``, so a shrinking board drags the window up to its last row. ``n_rows`` may be 0,
    when there are no rows at all: then the window holds at the start."""
    o = max(0, int(offset))
    c = clamp_row(cursor, n_rows)
    if c < o + 1:
        o = c - 1
    elif c > o + COLS:
        o = c - COLS
    return min(max(0, o), max(0, int(n_rows) - COLS))


class DockLayout:
    """What the keys and the strip show, where the window is, and what a press sends. Pure functions of the state,
    the cursor and the clock — no device, no Pillow, no board."""

    def __init__(self) -> None:
        self.cursor = 1                    # the row the dock is pointing at, 1-based
        self.offset = 0                   # the 0-based first row the window shows
        self._seen = False                # whether a state has arrived at all: no board is not row 1
        self._selected: str | None = None
        self.cursor_until = 0.0                                 # when the cursor's glow goes out
        self.row = SESSIONS                # which row knob 4 points at: the sessions, or the actions
        self.action_cursor = 0             # which action the bottom row points at, 0-based
        self._pending: int | None = None   # the row the board highlighted while the knob was on the other row
        self.start_step: str | None = None  # which step of the restart page the dock is on, while the board has it up
        self.start_offset = 0              # the 0-based first recent row the top row shows on its first step
        self.harness = 0                   # the harness its second step has picked, 0-based into `options`
        self.harness_offset = 0
        self.metrics: dict | None = None   # the hub's GET /v1/metrics body, as the app polls it
        self.metric_page = 0               # which of the strip's metrics pages knob 1 is on, 0-based

    # ----------------------------------------------------------------------------------------- the cursor

    def rows(self, state: dict | None) -> list[dict]:
        return [r for r in ((state or {}).get("rows") or []) if r]

    def n_rows(self, state: dict | None) -> int:
        return len(self.rows(state))

    def row_at(self, state: dict | None, n: int) -> dict | None:
        """The row numbered ``n``, as the state lists them."""
        for i, r in enumerate(self.rows(state)):
            if r.get("n", i + 1) == n:
                return r
        return None

    def row_of_key(self, state: dict | None, key: str | None) -> int | None:
        """The 1-based number of the row whose session ``key`` is, or None when there is no such row."""
        for i, r in enumerate(self.rows(state)):
            if key and r.get("key") == key:
                return r.get("n", i + 1)
        return None

    def follow(self, state: dict | None) -> None:
        """The cursor follows the board: when a pushed state's ``selected_key`` is a different row from the one
        before it, point at that row. The first state starts on the highlighted row, or row 1 when there is none. A
        row that has gone is clamped rather than followed.

        Only while knob 4 points at the sessions row: with the bottom row up the board's highlight is *remembered* —
        `_pending` — and the cursor is left where it was, so it is still there when the knob comes back and the
        highlight then lands in the window. The actions row's position is nobody's to move but the knob's."""
        if not state:
            return
        self._follow_start(state)
        selected = state.get("selected_key")
        first = not self._seen
        moved = first or selected != self._selected     # the BOARD's highlight changed — not merely differs from ours
        self._seen = True
        self._selected = selected
        n = self.row_of_key(state, selected) if selected is not None else None
        if n is not None and moved:
            if self.row == SESSIONS:
                self.move(n, state)                    # the board moved the highlight, and that row is the focused one
            else:
                self._pending = n                      # …or the knob is on the other row: it lands when it comes back
        else:
            self.set_cursor(self.cursor, state)         # the same row, or one that has gone: pull both back inside

    def _follow_start(self, state: dict) -> None:
        """The board's restart page coming up starts the dock on its first step, the knob on the top row; the page
        going away (resumed, launched, cancelled — from here or the board's own keys) ends it."""
        if state.get("modal") != "start":
            self.start_step = None
            return
        if self.start_step is None:
            self.start_step, self.row, self.action_cursor = START_SESSIONS, SESSIONS, 0
            self.start_offset = self.harness = self.harness_offset = 0
        start = state.get("start") or {}
        recents = start.get("recents") or []
        self.start_offset = window_offset(self.start_offset, int(start.get("cursor") or 0) + 1, len(recents))
        self.harness = min(max(0, self.harness), max(0, len(state.get("options") or []) - 1))
        self.harness_offset = window_offset(self.harness_offset, self.harness + 1, len(state.get("options") or []))

    def move(self, n: int, state: dict | None = None) -> None:
        """Point the sessions row at row ``n``, whichever way it got there: the window then shows the cursor, or
        moves the least it can to show it. With no state to count the rows from, the cursor is still clamped to what
        the window holds."""
        n_rows = self.n_rows(state) if state is not None else self.offset + COLS
        self.set_cursor(n, state, n_rows=n_rows)

    def set_cursor(self, n: int, state: dict | None = None, n_rows: int | None = None) -> None:
        """The one place the cursor and the window move together, so every path — a knob turn, a top-row key, the
        board's highlight, rows shrinking — follows the same rule: the cursor clamped to the rows there, and the
        window moved only when the cursor left it, then clamped to the rows there."""
        rows = self.n_rows(state) if n_rows is None or state is not None else n_rows
        self.cursor = clamp_row(n, rows)
        self.offset = window_offset(self.offset, self.cursor, rows)

    def turn(self, delta: int, state: dict | None) -> None:
        """Knob 4 turned one detent on the *sessions* row. The dock's own business: the cursor moves, the board hears
        nothing. With no board there is nothing to point at, so the cursor stays."""
        if state is None:
            return
        self.move(self.cursor + delta, state)         # past either end, the cursor is clamped — it never wraps

    def action_move(self, n: int) -> None:
        """Point the bottom row at action ``n``: pulled inside 0..len(ACTION_CMDS) - 1, and never wrapping. Each row
        keeps its own position, so this moves the actions and leaves the sessions' cursor and window alone."""
        count = len(START_BUTTONS[self.start_step]) if self.start_step else len(ACTION_CMDS)
        self.action_cursor = min(max(0, int(n)), count - 1)

    def turn_actions(self, delta: int) -> None:
        """Knob 4 turned one detent on the *actions* row: one action along, and the board hears nothing at all."""
        self.action_move(self.action_cursor + delta)

    def toggle_row(self, state: dict | None = None) -> None:
        """The knob over to the other row. Neither row's position moves — the sessions' cursor and the actions' each
        keep where they were — and the glow lights on the row that is now the focused one. Coming back to the sessions
        row also takes the row the board highlighted while the knob was on the other one, if there was one."""
        self.row = SESSIONS if self.row == ACTIONS_ROW else ACTIONS_ROW
        if self.row == SESSIONS and self._pending is not None:
            self.move(self._pending, state)
            self._pending = None

    def key_rows(self, state: dict | None) -> list[dict | None]:
        """The five rows the top row shows, left to right — None where there is no row."""
        rows = self.rows(state)
        return [rows[self.offset + i] if self.offset + i < len(rows) else None for i in range(COLS)]

    # ------------------------------------------------------------------------------------------- the faces

    def plan(self, state: dict | None, t: float | None = None) -> dict[int, DockFace]:
        """Every face as it stands, keyed by the image slot each goes to: the top row 11..15, the bottom row 6..10, and
        the strip's four zones 1..4. Every key is here, whether or not there is a board — the dock shows all ten keys
        either way, and a face that is missing would stay on the plastic from the last paint. At time ``t`` the
        cursor's glow shows only within CURSOR_SHOW_S of the knob's last turn or press, and only on the focused row;
        with no ``t`` it always shows. The strip is the board's CPU/GPU page unless the restart page is up or knob
        4's glow is showing on the sessions row; then it is one face over all four zones."""
        glow = self.glowing(t)
        if self.start_step and state is not None and state.get("modal") == "start":
            return self.start_plan(state, glow)
        faces: dict[int, DockFace] = {}
        faces.update(self.key_plan(state, glow))
        faces.update(self.action_plan(state, glow))
        faces.update(self.strip_plan(state, t, glow))
        return faces

    def key_plan(self, state: dict | None, glow: bool) -> dict[int, DockFace]:
        """The top row: the five rows the window shows, each its number, title, dot and slot colour, and a blank face
        where there is no row — the keys past the last one are planned too, or they keep the last paint."""
        faces: dict[int, DockFace] = {}
        for i, r in enumerate(self.key_rows(state) if state is not None else [None] * COLS):
            if r is None:
                faces[dock_slot(i)] = DockFace()
                continue
            n = r.get("n", self.offset + i + 1)
            faces[dock_slot(i)] = DockFace(lines=(_title(r.get("title")),), number=n,
                                           dot=DOT.get(r.get("state"), DOT["unknown"]),
                                           bg=SLOT_BG[(n - 1) % len(SLOT_BG)], top_bar=bool(r.get("visible")),
                                           cursor=glow and self.row == SESSIONS and n == self.cursor)
        return faces

    def action_plan(self, state: dict | None, glow: bool) -> dict[int, DockFace]:
        """The bottom row: the board's commands, or `cancel` while it has a modal up."""
        return {dock_slot(STRIP + i): self.action_face(state, code, glow)
                for i, code in enumerate(ACTION_CODES)}

    def strip_plan(self, state: dict | None, t: float | None, glow: bool) -> dict[int, DockFace]:
        """The strip's four zones, each its own face: the board's CPU/GPU page, or the one thing that stands in for it
        while the restart page is up or knob 4's glow is showing on the sessions row."""
        return {slot: face for (_box, slot), face in zip(strip_boxes(), self.strip_zones(state, t, glow))}

    def action_face(self, state: dict | None, code: int, glow: bool = False) -> DockFace:
        """One bottom-row key: the command it sends, or — while the board has a modal up — `cancel`, except the kill key
        under a confirm, which says "KILL ✓". It wears the glow when ``glow`` says the knob points at this row, its own
        action, and its time is still up."""
        i = ACTION_CODES.index(code)
        lines, bg = (ACTION_LABELS[i],), ACTION_KEY_BG[i]
        modal = (state or {}).get("modal")
        if modal is not None:
            if modal == "confirm" and code == KILL_CODE:
                lines, bg = ("KILL", "✓"), CONFIRM_BG
            else:
                lines, bg = ("cancel",), ACTION_BG
        return DockFace(lines=lines, bg=bg, cursor=glow and self.row == ACTIONS_ROW and self.action_cursor == i)

    # ----------------------------------------------------------------------------------- the restart page

    def start_plan(self, state: dict, glow: bool) -> dict[int, DockFace]:
        """The restart page, as the dock shows it. First step: the top row is the page's recent sessions — the one its
        cursor is on (where a launch would start) with the white bar, a marked one with a ✓ — and the bottom row is host,
        cancel, next. Second step: the top row is the harnesses the page's host can start, the picked one barred, and
        the bottom row cancel, launch. The keys past a step's buttons are blank."""
        start = state.get("start") or {}
        faces: dict[int, DockFace] = {}
        if self.start_step == START_SESSIONS:
            recents = start.get("recents") or []
            cursor = int(start.get("cursor") or 0)
            for i in range(COLS):
                j = self.start_offset + i
                if j >= len(recents):
                    faces[dock_slot(i)] = DockFace()
                    continue
                r = recents[j]
                faces[dock_slot(i)] = DockFace(lines=(("✓ " if r.get("marked") else "") + _title(r.get("title")),),
                                               dot=DOT["ended"], top_bar=j == cursor,
                                               bg=SLOT_BG[i % len(SLOT_BG)],
                                               accent=CURSOR if r.get("marked") else None,
                                               cursor=glow and self.row == SESSIONS and j == cursor)
        else:
            options = state.get("options") or []
            ticked = int(start.get("marked") or 0) > 0        # launch resumes the ticked ones: no harness to pick
            for i in range(COLS):
                j = self.harness_offset + i
                if j >= len(options):
                    faces[dock_slot(i)] = DockFace()
                    continue
                faces[dock_slot(i)] = DockFace(lines=tuple(str(options[j].get("label") or "").split(" · ")),
                                               bg=ACTION_BG, top_bar=j == self.harness and not ticked, dim=ticked,
                                               cursor=glow and self.row == SESSIONS and j == self.harness)
        buttons = START_BUTTONS[self.start_step]
        for i in range(ACTIONS):
            if i >= len(buttons):
                faces[dock_slot(STRIP + i)] = DockFace()
                continue
            b = buttons[i]
            lines = ("host", str(start.get("host") or "this host")) if b == "host" else (b,)
            faces[dock_slot(STRIP + i)] = DockFace(lines=lines, bg=CONFIRM_BG if b == "launch" else ACTION_BG,
                                                   cursor=glow and self.row == ACTIONS_ROW and self.action_cursor == i)
        strip = self.start_strip(state)
        for _, slot in strip_boxes():
            faces[slot] = strip
        return faces

    def start_strip(self, state: dict) -> DockFace:
        """The strip on the restart page: the session the page's cursor is on, or the harness the second step picked
        and where it would start."""
        start = state.get("start") or {}
        recents = start.get("recents") or []
        host = start.get("host") or "this host"
        here = recents[int(start.get("cursor") or 0)] if recents else None
        marked = int(start.get("marked") or 0)
        if self.start_step == START_HARNESS and marked:
            return DockFace(lines=(f"resume {marked} ticked",), small=("launch brings them back as they ran",))
        if self.start_step == START_HARNESS:
            options = state.get("options") or []
            label = str(options[self.harness].get("label") or "") if options else "—"
            return DockFace(lines=(f"launch {label}",),
                            small=(f"on {host}" + (f" · in {_title(here.get('title'))}" if here else ""),))
        if here is None:
            return DockFace(lines=("nothing to resume",), small=(f"restart · on {host}",), dim=True)
        return DockFace(lines=(_title(here.get("title")),),
                        small=(f"restart · on {host}" + (f" · {marked} marked" if marked else ""),))

    def start_key(self, state: dict, i: int) -> list[dict]:
        """A top-row key on the restart page: on the first step, tick or untick the session it shows; on the second,
        pick the harness it shows (launch is the bottom row's)."""
        if self.start_step == START_SESSIONS:
            recents = (state.get("start") or {}).get("recents") or []
            j = self.start_offset + i
            return [{"cmd": "mark", "key": recents[j]["key"]}] if j < len(recents) else []
        j = self.harness_offset + i
        if j < len(state.get("options") or []):
            self.harness = j
        return []

    def start_button(self, state: dict, i: int) -> list[dict]:
        """A bottom-row button on the restart page. host and cancel are the board's (`start_host`, `cancel`); next is
        the dock's own step to the harnesses; launch resumes the sessions step one ticked (`submit`), or with none
        ticked is the page's digit for the picked harness (`pick`), which starts it new in the directory of the
        session the page's cursor is on, on the page's host."""
        buttons = START_BUTTONS[self.start_step]
        if i >= len(buttons):
            return []
        b = buttons[i]
        if b == "host":
            return [{"cmd": "start_host"}]
        if b == "cancel":
            return [{"cmd": "cancel"}]
        if b == "next":
            self.start_step, self.row, self.action_cursor = START_HARNESS, SESSIONS, 0
            self.harness = self.harness_offset = 0
            return []
        if int((state.get("start") or {}).get("marked") or 0):
            return [{"cmd": "submit"}]                  # launch resumes what step one ticked
        return [{"cmd": "pick", "n": self.harness + 1}] if state.get("options") else []

    def start_knob(self, state: dict, code: int, lit: bool) -> list[dict]:
        """Knob 4 on the restart page, as everywhere else: a turn moves the focused row's cursor, a lit press acts
        there, an unlit one moves the knob to the other row. On the first step a top-row turn is the page's own ▲▼
        (`move`), so its cursor is the board's; on the second the harness pick is the dock's."""
        if code in (0x70, 0x71):
            delta = -1 if code == 0x70 else +1
            if self.row == ACTIONS_ROW:
                self.turn_actions(delta)
                return []
            if self.start_step == START_SESSIONS:
                start = state.get("start") or {}
                cursor, n = int(start.get("cursor") or 0), len(start.get("recents") or [])
                return [{"cmd": "move", "delta": delta}] if 0 <= cursor + delta < n else []
            n = len(state.get("options") or [])
            self.harness = min(max(0, self.harness + delta), max(0, n - 1))
            self.harness_offset = window_offset(self.harness_offset, self.harness + 1, n)
            return []
        if code != 0x36:
            return []
        if not lit:
            self.row = SESSIONS if self.row == ACTIONS_ROW else ACTIONS_ROW
            return []
        if self.row == ACTIONS_ROW:
            return self.start_button(state, self.action_cursor)
        if self.start_step == START_SESSIONS:
            start = state.get("start") or {}
            recents, cursor = start.get("recents") or [], int(start.get("cursor") or 0)
            return [{"cmd": "mark", "key": recents[cursor]["key"]}] if cursor < len(recents) else []
        return self.start_button(state, START_BUTTONS[START_HARNESS].index("launch"))

    def strip(self, state: dict | None) -> DockFace:
        """The touch strip's face, while the strip says one thing over all four zones: the cursor's row over the
        background, or "no board" while there is no board. The metrics zones are four faces of their own — `plan`
        lays those out instead of asking this."""
        if state is None:
            return DockFace(lines=("no board",), dim=True)
        row = self.row_at(state, self.cursor) or {}
        return DockFace(lines=(_big(row),), small=_small(row))

    # ------------------------------------------------------------------------------------- the strip: metrics pages

    def picked(self, state: dict | None) -> list[str]:
        """The hosts the board chose to show (its `G` picker); an older board sends no such field, and then every
        host the hub has a sample from is shown."""
        hosts = (state or {}).get("metrics_hosts")
        return [h for h in hosts] if isinstance(hosts, list) else []

    def n_pages(self, state: dict | None) -> int:
        """How many pages the strip has to show: the summary, and one a shown host."""
        return len(dock_metrics.pages(self.metrics, self.picked(state)))

    def metric_zone(self, state: dict | None, zone: int, t: float | None = None) -> DockFace:
        """Zone ``zone`` (0..3) of the strip as one metrics face, on the page knob 1 is on."""
        return dock_metrics.zones(self.metrics, self.picked(state), self.metric_page)[zone]

    def strip_zones(self, state: dict | None, t: float | None = None,
                    glow: bool | None = None) -> list[DockFace]:
        """What the strip's four zones show, right now: the board's CPU/GPU page, unless the restart page is up or
        knob 4's glow is lit on the sessions row — then it is one thing over all four zones. With no board it is
        "no board". ``t`` is the clock and ``glow``, when it is handed, the glow ``plan`` already worked out for that
        same clock."""
        if state is None:                          # no board at all: the strip still says so, over all four zones
            one = self.strip(None)
            return [one] * 4
        if not self._strip_metrics(state, t, glow):
            return [self.strip(state)] * 4
        return dock_metrics.zones(self.metrics, self.picked(state), self.metric_page)

    def _strip_metrics(self, state: dict | None, t: float | None, glow: bool | None = None) -> bool:
        """Whether the strip is the metrics page rather than the sessions row's own face: unless knob 4's glow is
        showing on that row. (With no board there is no glow, so there is nothing to stand in the way — but `strip`
        says "no board" either way.)"""
        if self.start_step and (state or {}).get("modal") == "start":
            return False
        return not ((self.glowing(t) if glow is None else glow) and self.row == SESSIONS)

    def turn_metric(self, delta: int, state: dict | None = None) -> int:
        """Knob 1 turned one detent: one metrics page back or forward, wrapping — past the last host it comes back to
        the summary, and back off the summary goes to the last one. Returns the page it landed on."""
        n = self.n_pages(state)
        self.metric_page = (int(self.metric_page) + int(delta)) % n
        return self.metric_page

    def metric_page_first(self, state: dict | None = None) -> int:
        """Knob 1 pressed: the strip goes back to the summary page. Returns the page it landed on."""
        self.metric_page = 0
        return self.metric_page

    def on_knob1(self, state: dict | None, code: int, pressed: bool) -> list[dict]:
        """Knob 1's three events. It pages the strip's metrics and sends the board nothing at all — and it never
        touches knob 4's glow, which is the sessions row's business."""
        if code == KNOB1_PRESS:
            self.metric_page_first()
            return []
        if code in (KNOB1_LEFT, KNOB1_RIGHT):
            self.turn_metric(-1 if code == KNOB1_LEFT else +1, state)
        return []

    # ----------------------------------------------------------------------------------------- the presses

    def on_key(self, state: dict | None, code: int, pressed: bool) -> list[dict]:
        """A top-row key (codes 0x01..0x05) going down: swap in the row it shows, and point the sessions cursor at it
        — which also brings that row into view when the knob is over on the actions row. A key coming back up sends
        nothing at all, and nothing at all goes while the board is unreachable."""
        if not pressed or state is None or not (1 <= code <= COLS):
            return []
        if self.start_step and state.get("modal") == "start":
            return self.start_key(state, code - 1)
        r = self.key_rows(state)[code - 1]
        if r is None:
            return []
        n = r.get("n", self.offset + code)
        self.move(n, state)
        return [{"cmd": "slot", "n": n}]

    def on_action(self, state: dict | None, code: int, pressed: bool) -> list[dict]:
        """A bottom-row key (codes 0x06..0x0a) going down: while the board has a modal up every one of them is `cancel`
        — except the kill key under a confirm, which is the yes. Otherwise it is the MK.2's own command for that key.
        A key coming back up sends nothing, and nothing goes while the board is unreachable."""
        if not pressed or state is None or code not in ACTION_CODES:
            return []
        if self.start_step and state.get("modal") == "start":
            return self.start_button(state, ACTION_CODES.index(code))
        modal = (state or {}).get("modal")
        if modal is not None:
            if modal == "confirm" and code == KILL_CODE:
                return [{"cmd": "confirm", "yes": True}]
            return [{"cmd": "cancel"}]
        return [{"cmd": ACTION_CMDS[ACTION_CODES.index(code)]}]

    def on_knob4(self, state: dict | None, code: int, pressed: bool, t: float) -> list[dict]:
        """Knob 4's three events. The device sends turns (0x70 left, 0x71 right) and the press (0x36), and never a
        release.

        The knob always points at one of the two rows. A turn moves *that* row's cursor and the board hears nothing
        from the actions row at all; the press either acts on the row it points at — `slot` for the sessions row, the
        action's command for the bottom one — or, when its glow has gone out, points it at the other row and lights the
        glow there, so a second press within CURSOR_SHOW_S acts. It starts on the sessions row with its glow showing,
        so the first turn is the one that lights it and the first press is the one that activates."""
        if not pressed:
            return []
        if self.start_step and (state or {}).get("modal") == "start":
            lit = self.glowing(t)
            self.cursor_until = t + CURSOR_SHOW_S
            return self.start_knob(state, code, lit)            # the restart page: the knob walks it too
        if (state or {}).get("modal") is not None:
            return []                                           # a modal is the board's to answer; the knob stays put
        lit = self.glowing(t)                                   # whether the glow is up *before* this touch
        self.cursor_until = t + CURSOR_SHOW_S                   # touching the knob shows where it points
        if code in (0x70, 0x71):
            if self.row == ACTIONS_ROW:
                self.turn_actions(-1 if code == 0x70 else +1)   # clamped at either end; the board hears nothing
                return []
            if state is None:
                return []
            before = self.cursor
            self.turn(-1 if code == 0x70 else +1, state)
            return [{"cmd": "select", "n": self.cursor}] if self.cursor != before else []   # clamped at an end: nothing
        if code != 0x36:
            return []
        if lit:                                                # the glow is still up: the knob acts where it points
            return self._activate(state)
        self.toggle_row(state)                                  # …and with the glow gone, a press moves the knob over
        return []

    def glowing(self, t: float | None = None) -> bool:
        """Whether the cursor's glow is showing at time ``t``: within CURSOR_SHOW_S of the knob's last turn or press.
        With no ``t`` — the clock's not in hand, as when the layout only says what the keys look like — it is."""
        return t is None or t < self.cursor_until

    def _activate(self, state: dict | None) -> list[dict]:
        """What the knob's press means on the row it points at: the cursor's session into the main pane (`slot`), or
        the bottom row's action as its command."""
        if self.row == ACTIONS_ROW:
            if state is None:
                return []
            return [{"cmd": ACTION_CMDS[self.action_cursor]}]
        if state is None:
            return []
        return [{"cmd": "slot", "n": self.cursor}]

    def on_input(self, state: dict | None, code: int, pressed: bool, t: float) -> list[dict]:
        """Any of the dock's input codes, by where the code falls: the top row, the bottom row and knob 4 as above,
        knob 1 as the metrics pages, strip taps, the other knobs and swipes parsed and doing nothing for now."""
        if code in (0x70, 0x71):                                # a turn arrives as state 0 (measured): it is no release
            return self.on_knob4(state, code, True, t)
        if code in (KNOB1_LEFT, KNOB1_RIGHT):                    # knob 1 pages the strip; its turn arrives as state 0
            return self.on_knob1(state, code, pressed)
        if not pressed:
            return []
        if code in range(0x01, COLS + 1):
            return self.on_key(state, code, pressed)
        if code in ACTION_CODES:
            return self.on_action(state, code, pressed)
        if code in (0x70, 0x71, 0x36):
            return self.on_knob4(state, code, pressed, t)
        if code == KNOB1_PRESS:
            return self.on_knob1(state, code, pressed)
        return []


def _title(text) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= 10 else s[:9] + "…"


def _big(row: dict) -> str:
    """The strip's large line: the row's number and title."""
    n = row.get("n")
    return f"{n if n is not None else '–'} · {_title(row.get('title'))}"


def _small(row: dict) -> tuple[str, ...]:
    """The strip's small line: the row's host and state."""
    if not row:
        return ()
    return (f"{row.get('host') or '—'} · {row.get('state') or 'unknown'}",)


# the strip's CPU/GPU pages are `dock_metrics`'s, which takes DockFace and `_title` from here — imported when this
# module is whole, or the two would import each other
from ctxswitch.client import dock_metrics          # noqa: E402  (after `_title`, which it needs)


# ------------------------------------------------------------------------------------------------- drawing


def render(face: DockFace, box: tuple[int, int, int, int], canvas) -> bytes:
    """One face as the bytes the device wants: a crop of the one canvas, the text over it, and the whole thing JPEG
    quality 90 rotated 180° — how the vendor's SDK says the device takes images, as `streamdock/images.py` measured."""
    from PIL import Image, ImageDraw

    x, y, w, h = box
    cw, ch = canvas.size
    if not inside_canvas(box, canvas):  # a box off the canvas is a geometry bug, never a face to draw
        raise ValueError(f"box {box} is not inside the {cw}×{ch} canvas")
    img = canvas.crop((x, y, x + w, y + h)).convert("RGB")
    if img.size != (w, h):  # one that cropped short would draw the face on the wrong picture
        raise ValueError(f"box {box} cropped to {img.size[0]}×{img.size[1]} on a {cw}×{ch} canvas, not {w}×{h}")
    d = ImageDraw.Draw(img)
    if face.bg:
        d.rectangle((0, 0, w - 1, h - 1), fill=_hex(face.bg))     # the key's own solid colour, over the black canvas
    if face.accent:
        d.rectangle((0, h - 5, w - 1, h - 1), fill=_hex(face.accent))
    if face.top_bar:
        d.rectangle((0, 0, w - 1, 4), fill=_hex(WHITE))
    if face.dot:
        d.ellipse((w - 18, 9, w - 8, 19), fill=_hex(face.dot), outline=_hex(WHITE), width=1)
    ink = "#9a9a9a" if face.dim else WHITE
    y0 = _text_y(face, h)
    for line, size, bold in _lines(face, w):
        for wrapped in (_wrap(line, w, size) if size <= 15 else line.split("\n")[:1]):
            d.text((6, y0), wrapped, fill=_hex(ink), font=_font(size, bold=bold),
                   stroke_width=2, stroke_fill=BLACK)
            y0 += size + 3
    if face.cursor:
        d.rectangle((1, 1, w - 2, h - 2), outline=_hex(CURSOR), width=5)
    img = img.rotate(180)
    b = io.BytesIO()
    img.save(b, "JPEG", quality=JPEG_QUALITY)
    return b.getvalue()


def describe(face: DockFace) -> str:
    """A face in words — what `ctx dock --no-device` prints instead of painting."""
    return (f"{' | '.join(' '.join(l.split()) for l in face.lines)!r}"
            + (f" small={' | '.join(' '.join(l.split()) for l in face.small)!r}" if face.small else "")
            + (f" n={face.number}" if face.number else "")
            + (f" bg={face.bg}" if face.bg else "")
            + (f" dot={face.dot}" if face.dot else "") + (f" accent={face.accent}" if face.accent else "")
            + (" top_bar" if face.top_bar else "") + (" cursor" if face.cursor else "") + (" dim" if face.dim else ""))


def _lines(face: DockFace, w: int) -> list[tuple[str, int, bool]]:
    """The face's text, each line at the size it is drawn. A key shows its number big over the title, then the small
    lines; a strip face — which has no number of its own — shows its large line big and its small line small."""
    if face.number is not None:
        out = [(str(face.number), 30, True)]
        out += [(line, _fit(line, w, 20), True) for line in face.lines]
    else:
        out = [(line, _fit(line, w, 22), True) for line in face.lines]
    out += [(line, _fit(line, w, 12), False) for line in face.small]
    return out


def _fit(line: str, w: int, size: int) -> int:
    while size > 9 and _font(size).getlength(line) > w - 12:
        size -= 1
    return size


def _text_y(face: DockFace, h: int) -> int:
    total = sum(size + 3 for _, size, _ in _lines(face, 96))
    return max(8, (h - total) // 2)


# ------------------------------------------------------------------------------------------------ the device


@dataclass
class InputEvent:
    """One input report, decoded: the code and its state (1 pressed, 0 released or a turn)."""
    code: int
    state: int


def parse_report(data: bytes) -> InputEvent | None:
    """One input report as an event, or None when it isn't one.

    A report opens with ``ACK``; the ones that carry an ``ARX`` tag are touch points, ignored for now. Code 0 is the
    device acking our own write, so it is not an event either — and neither is a code 0 whose state byte is 0, which
    is what an ack's tail looks like. The tail of a report is not always there — a turn or a swipe arrives with only
    its code byte — so a state byte that isn't there reads as 0, which is what the captured reports show."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 10:
        return None
    if bytes(data[:3]) != b"ACK" or b"ARX" in bytes(data):
        return None
    code = data[9]
    state = data[10] if len(data) > 10 else 0
    if code == 0 and state == 0:
        return None
    return InputEvent(code=code, state=state)


def find_device(sysfs: str | Path = "/sys/class/hidraw") -> str | None:
    """The hidraw node of the N4 Pro's vendor interface, or None.

    The dock shows as two nodes, both with the same USB id: the vendor one (interface 0xFFA0) and a keyboard. The
    node whose report descriptor opens with ``06 a0 ff`` is the one that speaks CRT."""
    root = Path(sysfs)
    try:
        nodes = sorted(root.glob("hidraw*"))
    except OSError:
        return None
    for node in nodes:
        try:
            ids = dict(line.split("=", 1) for line in (node / "device" / "uevent").read_text(errors="replace").splitlines()
                       if "=" in line)
        except OSError:
            continue
        if ids.get("HID_ID") != f"{VENDOR_BUS}:{VENDOR_ID}:{PRODUCT_ID}":
            continue
        try:
            if (node / "device" / "report_descriptor").read_bytes()[:3] == VENDOR_DESCRIPTOR:
                return str(node)
        except OSError:
            continue
    return None


class N4Pro:
    """The dock over its hidraw node: writes are whole reports under one lock, and a reader thread turns every input
    report into an event handed to whoever asked."""

    def __init__(self, sysfs: str | Path = "/sys/class/hidraw", on_input=None, log=lambda m: None):
        self.on_input = on_input or (lambda ev: None)
        self.log = log
        self.sysfs = sysfs
        self.fd: int | None = None
        self.path: str | None = None
        self._lock = threading.Lock()
        self._reader: threading.Thread | None = None
        self._stop = threading.Event()

    def open(self) -> str:
        """Find the device, open it, and start reading. Returns its sysfs path."""
        path = find_device(self.sysfs)
        if path is None:
            raise RuntimeError("no N4 Pro dock on the USB bus")
        self.fd = os.open(f"/dev/{Path(path).name}", os.O_RDWR)   # the sysfs node names the /dev one
        self.path = path
        self._stop.clear()
        self._reader = threading.Thread(target=self._read_loop, args=(self.fd,), daemon=True, name="n4pro-reader")
        self._reader.start()
        return path

    def close(self) -> None:
        fd, self.fd = self.fd, None
        self._stop.set()
        reader, self._reader = self._reader, None
        if reader is not None:
            reader.join(timeout=1.0)
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def alive(self) -> bool:
        """Whether we still hold a node that is there: the handle, and its sysfs path still on the bus."""
        return self.fd is not None and self.path is not None and Path(self.path).exists()

    def write(self, payload: bytes) -> None:
        """One report: id 0x00 + payload, padded to 1024 bytes of payload. Under the lock, so a heartbeat can never
        land in the middle of an image's reports."""
        if len(payload) > 1024:
            raise ValueError("a report's payload is at most 1024 bytes")
        report = (bytes([0]) + payload).ljust(REPORT, b"\x00")
        with self._lock:
            os.write(self.fd, report)

    def crt(self, command: bytes, *args) -> None:
        """One CRT command, as one report: ``CRT\\0\\0``, the command, and its arguments — each bytes (a command's own
        fields, including its zero-filled slots), a single number, or an (r, g, b) tuple, a colour going out as its
        three bytes."""
        parts = b""
        for c in args:
            if isinstance(c, bytes):
                parts += c
            elif isinstance(c, tuple):
                parts += bytes(c)
            else:
                parts += bytes([c])
        self.write(b"CRT\0\0" + command + parts)

    def init(self) -> None:
        """Wake it, set the lights, turn vibration off, and point knob 4's LED at the cursor colour."""
        self.crt(b"DIS")
        self.crt(b"LIG", b"\0\0", BRIGHTNESS)
        self.crt(b"QUCMD", 0x1F, 0x11, 0x00, 0xFF, 0x00, 0x11)
        self.crt(b"LBLIG", DIAL_BRIGHTNESS)
        self.crt(b"SETLB", *([_hex("#000000")] * 3 + [_hex(CURSOR)]))

    def heartbeat(self) -> None:
        self.crt(b"CONNECT")

    def send_image(self, slot: int, jpeg: bytes) -> None:
        """One image into one slot: the BAT header — length high, length low, slot — then the JPEG in chunks."""
        self.crt(b"BAT", b"\0\0", len(jpeg) >> 8, len(jpeg) & 0xFF, slot)
        for i in range(0, len(jpeg), CHUNK):
            self.write(jpeg[i:i + CHUNK])

    def flush(self) -> None:
        """STP: show everything since the last one."""
        self.crt(b"STP")

    def _read_loop(self, fd: int) -> None:
        while not self._stop.is_set():
            try:
                data = os.read(fd, 512)
            except (OSError, ValueError):
                return                                        # the node went away: the app finds out on its next write
            ev = parse_report(data)
            if ev is None:
                continue
            try:
                self.on_input(ev)
            except Exception as e:                              # noqa: BLE001 - a bad callback must not kill the reader
                self.log(f"reader: {e}")


def key_area() -> tuple[int, int]:
    """The key block: five 112 px keys and the four gutters between them, two key rows and the one gutter between
    them."""
    return COLS * KEY_W + (COLS - 1) * GUTTER, 2 * KEY_H + GUTTER


def strip_y() -> int:
    """The strip's y: below the two key rows, and a gutter below them."""
    return key_area()[1] + GUTTER


def canvas_size() -> tuple[int, int]:
    """The one canvas's size. The strip is wider than the key block, so the canvas is as wide as the strip and the
    keys sit centred on it — which is what lets a trace run on from a key onto the margin beside it and under the
    strip."""
    keys_w = key_area()[0]
    return max(keys_w, STRIP_W * 4), strip_y() + STRIP_H


def key_x(i: int) -> int:
    """The x of key ``i``'s column: the key block centred on the canvas."""
    return (canvas_size()[0] - key_area()[0]) // 2 + i * (KEY_W + GUTTER)


def key_box(index: int) -> tuple[tuple[int, int, int, int], int]:
    """Where face ``index`` sits on the canvas and the image slot it goes to: keys 0..4 are the top row (slots
    11..15), keys 5..9 the bottom row (slots 6..10)."""
    row, i = divmod(index, COLS)
    x, y = key_x(i), row * (KEY_H + GUTTER)
    return (x, y, KEY_W, KEY_H), 11 + i if row == 0 else 6 + i


def dock_slot(index: int) -> int:
    """The image slot face ``index`` goes to — the same numbering `key_box` gives it, so a plan and the device agree
    without either knowing about the other."""
    return key_box(index)[1]


def slot_box(slot: int) -> tuple[int, int, int, int]:
    """The crop box for image slot ``slot``: a key's own, or — for the strip's four zones — the one zone of the strip's
    one picture that slot shows."""
    for i in range(KEYS):
        if dock_slot(i) == slot:
            return key_box(i)[0]
    for box, zone in strip_boxes():
        if zone == slot:
            return box
    raise ValueError(f"slot {slot} is not one of the dock's {KEYS + len(strip_boxes())} faces")


def strip_boxes() -> list[tuple[tuple[int, int, int, int], int]]:
    """The strip's four zones: one 704×112 picture below the keys, cut in four, going to slots 1..4."""
    y = strip_y()
    return [((z * STRIP_W, y, STRIP_W, STRIP_H), z + 1) for z in range(4)]


def inside_canvas(box: tuple[int, int, int, int], canvas) -> bool:
    """Whether a crop box lies wholly within the canvas — a box that doesn't is a bug in the geometry above, and
    `render` raises rather than quietly cropping to whatever fit. A box is `(x, y, w, h)` as PIL wants it; the canvas
    is an image or a `(width, height)` pair."""
    x, y, w, h = box
    cw, ch = canvas.size if hasattr(canvas, "size") else canvas
    return x >= 0 and y >= 0 and w > 0 and h > 0 and x + w <= cw and y + h <= ch


def plain_canvas(width: int, height: int):
    """One canvas ``width``×``height`` pixels of plain black: the keys' own solid colours are drawn over it, so the
    canvas only has to be the size the crop boxes are cropped from."""
    from PIL import Image

    return Image.new("RGB", (int(width), int(height)), BLACK)


# ----------------------------------------------------------------------------------------------------- app


class DockApp:
    """The dock, the board, and the repaint that keeps one showing the other.

    The layout decides; the app carries it out. Every face is cached and only a face that *changed* goes back on the
    wire, images go out as one batch and then one STP, and the device — which can leave — is re-inited and repainted
    in full when it comes back, from the state already held."""

    def __init__(self, device=None, board=None, layout: DockLayout | None = None, log=print,
                 heartbeat_s: float = HEARTBEAT_S, open_device=None, poll_s: float = DEVICE_POLL_S,
                 clock=time.monotonic, no_device: bool = False, fetch_metrics=None,
                 metrics_s: float = METRICS_S):
        self.device = device
        self.board = board
        self.fetch_metrics = fetch_metrics         # the hub's GET /v1/metrics body; None means never ask
        self.metrics_s = metrics_s
        self._metrics_thread: threading.Thread | None = None
        self._metrics_said = False
        self.layout = layout or DockLayout()
        self.log = log
        self.heartbeat_s = heartbeat_s
        self.open_device = open_device
        self.poll_s = poll_s
        self.clock = clock
        self.no_device = no_device
        self.state: dict | None = None
        self.faces: dict[int, DockFace] = {}
        self.canvas = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self._timers: list[asyncio.Task] = []
        self._gone_logged = False
        self._waiting_logged = False

    def start(self, loop=None) -> None:
        self.loop = loop or asyncio.get_running_loop()
        self.board.subscribe(self._state, loop=self.loop)
        if self.fetch_metrics is not None:
            self._start_metrics()
        if self.heartbeat_s:
            self._timers.append(self.loop.create_task(self._heartbeat()))
        if not self.no_device and self.open_device is not None:
            self._timers.append(self.loop.create_task(self._watch()))
            if self.device is None:
                self._try_open()                                    # nothing attached yet: said once, waited in
        self.refresh(self.board.state)

    async def stop(self) -> None:
        timers, self._timers = self._timers, []
        for task in timers:
            task.cancel()
        for task in timers:
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as e:                              # noqa: BLE001 - closing down: say it, carry on
                self.log(f"timer: {e}")
        self._close_device()

    # ----------------------------------------------------------------------------------------- the device

    def _ensure_canvas(self):
        if self.canvas is None and not self.no_device:
            w, h = canvas_size()
            self.canvas = plain_canvas(w, h)
        return self.canvas

    def _close_device(self) -> None:
        device, self.device = self.device, None
        if device is not None:
            try:
                device.close()
            except Exception:                                   # noqa: BLE001 - we are on our way out
                pass

    def _mark_gone(self) -> None:
        """The device said no, or its node went: drop it and wait for one to come back — said once, not once per
        press, the way ``ctx deck`` says a Stream Deck has gone."""
        if self.device is None:
            return
        device, self.device = self.device, None
        if not self._gone_logged:
            self._gone_logged = True
            self.log("N4 Pro dock gone: waiting for it to come back")
        try:
            device.close()
        except Exception:                                       # noqa: BLE001 - it is already gone
            pass

    def _try_open(self) -> None:
        """One look for a dock: one found, take it up; none, say so once and wait for the next poll. Nothing here can
        take the app down — a machine with no dock plugged in is the ordinary state of one, not a fault."""
        try:
            device = self.open_device()
        except asyncio.CancelledError:
            raise
        except Exception as e:                                  # noqa: BLE001 - "no dock found" arrives this way
            if not self._waiting_logged:
                self._waiting_logged = True
                self.log(f"no N4 Pro dock: waiting for one — {e}")
            return
        if device is None:
            return
        self._take_device(device)

    def _take_device(self, device) -> None:
        """A device that turned up, brought up as one that was open at startup: re-inited, every face cleared (the
        plastic shows what the last process painted, not what our cache thinks), and painted from the state held."""
        self.device = device
        self.faces = {}
        self._gone_logged = self._waiting_logged = False
        try:
            device.init()
        except asyncio.CancelledError:
            raise
        except OSError:
            self._mark_gone()
            return
        painted = self._paint()
        if self.device is device:
            self.log(f"N4 Pro dock back: {getattr(device, 'path', None) or device} ({painted} faces)")

    async def _watch(self) -> None:
        """The timer over `_device_poll`: `DEVICE_POLL_S` apart, which is how long a dock that left stays dark before
        this process goes looking for it again."""
        while True:
            await asyncio.sleep(self.poll_s)
            try:
                self._device_poll()
            except asyncio.CancelledError:
                raise
            except Exception as e:                              # noqa: BLE001 - the poll outlives any one device
                self.log(f"device watch: {e}")

    def _device_poll(self) -> None:
        """One look: with no device, try to find one; with one, make sure it is still there — the handle, and its node
        still on the bus. A dock that answers nothing costs a method call, so the poll is never the expensive half."""
        if self.device is None:
            self._try_open()
        elif not self._device_alive():
            self._mark_gone()

    def _device_alive(self) -> bool:
        """Whether the device we hold is still the one on the bus. A device that can't say — no `alive` to ask — is
        taken at its word, and one that says no is gone: `_mark_gone` closes the handle and lets the poll take up the
        one that comes back."""
        device = self.device
        check = getattr(device, "alive", None)
        if check is None:
            return True
        try:
            return bool(check())
        except Exception as e:                                  # noqa: BLE001 - a dock that can't say has gone
            self.log(f"device: {e}")
            return False

    def _call(self, fn) -> bool:
        """One call to the device we hold, where an error can only mean it isn't there: drop it, said once."""
        try:
            fn()
            return True
        except asyncio.CancelledError:
            raise
        except OSError:
            self._mark_gone()
            return False

    async def _heartbeat(self) -> None:
        while True:
            await asyncio.sleep(self.heartbeat_s)
            if self.device is not None:
                self._call(self.device.heartbeat)

    # ------------------------------------------------------------------------------------------- painting

    def _start_metrics(self) -> None:
        """The hub's metrics on their own clock, in a thread of their own: the strip's page is data the dock did not
        ask the board for, and a hub that answers slowly must not hold up the keys."""
        self._metrics_thread = threading.Thread(target=self._metrics_loop, daemon=True, name="dock-metrics")
        self._metrics_thread.start()

    def _metrics_loop(self) -> None:
        """Poll until the process ends — a daemon, so nothing holds it open. Each turn is the loop's: it asks for the
        body, waits `METRICS_S` on its own clock and hands what came back over, so the app's `_paint` stays on its
        thread."""
        while True:
            body, err = None, None
            try:
                body = self.fetch_metrics()
            except Exception as e:                              # noqa: BLE001 - a hub that is down is a None body
                err = str(e) or e.__class__.__name__
            if self.loop is not None:
                try:
                    self.loop.call_soon_threadsafe(self._metrics_hand, body, err)
                except RuntimeError:                            # the loop has closed: the dock is going, so is this
                    return
            time.sleep(self.metrics_s)

    def _metrics_hand(self, body: dict | None, err: str | None = None) -> None:
        """One poll's answer, on the loop's thread: the strip's page is the body, and the faces follow it. An error
        says so once — not every two seconds — and still clears the strip, which then reads "no metrics"."""
        if err is not None and not self._metrics_said:
            self._metrics_said = True
            self.log(f"hub metrics: {err}")
        if err is None:
            self._metrics_said = False
        self.set_metrics(body)

    def set_metrics(self, body: dict | None) -> int:
        """Take the hub's metrics body: the strip's page, repainted — only the slots that changed go out."""
        self.layout.metrics = body
        return self._paint()

    def _state(self, state: dict | None) -> None:
        self.refresh(state)

    def refresh(self, state: dict | None) -> int:
        """Take a state the board sent: follow the highlight if it moved, then paint every face whose face changed.
        Returns how many were painted."""
        self.state = state
        self.layout.follow(state)
        return self._paint()

    def _paint(self) -> int:
        """The faces as they stand, on the device if there is one: only the changed ones, as one batch and one STP.
        A plan is keyed by image slot, and every slot says where its picture is cropped from, so the strip's four zones
        — one picture cut in four — each carry their own box."""
        plan = self.layout.plan(self.state, self.clock())
        changed = {slot: f for slot, f in plan.items() if self.faces.get(slot) != f}
        if self.no_device:
            for slot in sorted(changed):
                print(f"slot {slot}: {describe(changed[slot])}")
            self.faces.update(changed)
            return len(changed)
        if self.device is None or not changed:
            return 0
        self._ensure_canvas()
        try:
            for slot in sorted(changed):
                box = slot_box(slot)
                self.device.send_image(slot, render(changed[slot], box, self.canvas))
            self.faces.update(changed)
            self.device.flush()
        except OSError:
            self._mark_gone()
            return 0
        return len(changed)

    # --------------------------------------------------------------------------------------------- input

    def _input(self, ev: InputEvent) -> None:
        """The reader thread's hand-off: a press is the loop's to handle, on the loop's thread."""
        if self.loop is None or self.device is None:
            return
        self.loop.call_soon_threadsafe(self._handle, ev)

    def _handle(self, ev: InputEvent) -> None:
        """One input report, on the loop's thread. With no device there is no finger on this dock, and an event that
        arrives from a handle being torn down is dropped rather than sent: it moves the cursor nowhere and reaches the
        board nothing. Only a dock we hold presses anything."""
        if self.device is None:
            return
        reqs = self.layout.on_input(self.state, ev.code, ev.state == 1, self.clock())
        self._paint()                    # a turn sends nothing but moves the cursor: _paint sends only what changed
        if self.loop is not None and ev.code in (0x70, 0x71, 0x36):
            self.loop.call_later(CURSOR_SHOW_S + 0.05, self._paint)   # …and the glow goes out when its time is up,
                                                                      # which brings the strip's metrics back
        for req in reqs:
            _send(self.board, req, self.loop, self.log)

    def press(self, code: int, pressed: bool = True) -> None:
        """An input event, for a hand-driven test or a fake device."""
        self._handle(InputEvent(code, 1 if pressed else 0))


def _send(board, req: dict, loop, log) -> None:
    """One request to the board, from whichever thread the dock's reader handed it to."""
    try:
        _request(board, req["cmd"], {k: v for k, v in req.items() if k != "cmd"}, loop, log)
    except Exception as e:                                      # noqa: BLE001 - a press is not worth a traceback
        log(f"{req['cmd']}: {e}")


# ------------------------------------------------------------------------------------------------------- CLI


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="ctx dock", description="An N4 Pro Stream Dock as a session picker.")
    ap.add_argument("--sock", default=None, help="the board's control socket "
                                                 "(default ~/.local/state/ctxswitch/board.sock)")
    ap.add_argument("--no-device", action="store_true", help="no dock attached: print the faces instead of drawing them")
    a = ap.parse_args(argv)
    if not a.no_device:
        try:
            import PIL                                          # noqa: F401 - the background is drawn, not stored
        except ImportError:
            print("the Stream Deck library isn't installed: install with: uv pip install -e '.[deck]'")
            return 2
    log = lambda m: print(m, file=sys.stderr)                   # noqa: E731 - the same shape as `ctx deck`
    board = BoardClient(sock_path(a.sock), log=log)

    def open_device() -> N4Pro:
        # a dock opened, its reader handing every event to the app — the poll calls this until one is found
        dev = N4Pro(on_input=lambda ev: app._input(ev), log=log)
        dev.open()
        return dev

    from ctxswitch.client.hubclient import HubClient
    from ctxswitch.common.config import load
    hub = HubClient(load())                                   # one client for every poll: its connection is reused

    def fetch_metrics() -> dict:
        # the strip's CPU/GPU page, asked of the hub every METRICS_S — an older hub has no such route
        return hub.metrics()

    app = DockApp(device=None, board=board, log=log, no_device=a.no_device,
                  open_device=None if a.no_device else open_device, fetch_metrics=fetch_metrics)
    loop = asyncio.new_event_loop()
    closing: list[asyncio.Task] = []

    def _stop() -> None:
        if closing:
            return
        closing.append(loop.create_task(_shutdown(app)))

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _stop)
            continue
        except (NotImplementedError, RuntimeError, ValueError):     # Windows, or not the main thread
            pass
        try:
            signal.signal(sig, lambda *_f: loop.call_soon_threadsafe(_stop))
        except (ValueError, OSError):                               # pragma: no cover - no signals for this process
            print("can't catch Ctrl-C here: close this terminal to stop it", file=sys.stderr)
    try:
        loop.run_until_complete(_start(app, loop))
        loop.run_forever()
    finally:
        if not closing:
            loop.run_until_complete(_shutdown(app, stop_loop=False))
        loop.run_until_complete(_drain(closing, loop))
        loop.close()
    return 0


async def _drain(closing: list, loop) -> None:
    if closing:
        try:
            await asyncio.wait_for(closing[0], timeout=10)
        except Exception as e:                                    # noqa: BLE001 - it already failed; say so and leave
            print(f"shutdown: {e}", file=sys.stderr)
    if loop.is_running():                                         # pragma: no cover - only if _shutdown never ran
        loop.stop()


async def _start(app: DockApp, loop) -> None:
    app.board.connect(loop=loop)
    app.start(loop=loop)


async def _shutdown(app: DockApp, stop_loop: bool = True) -> None:
    await app.board.stop()
    await app.stop()
    if stop_loop:
        asyncio.get_running_loop().stop()


if __name__ == "__main__":                                      # pragma: no cover
    sys.exit(main(sys.argv[1:]))