"""`ctx dock`: the touch strip as the board's CPU/GPU view, and knob 1 walking its pages.

The layout is the whole decision — no Pillow, no device, no board, the clock handed in — so a page is a list of
strings, and the app half is the fake device recording what went out: a metrics body arriving must repaint the strip
and nothing else.
"""
from __future__ import annotations

import pytest

from ctxswitch.client import dock
from ctxswitch.client.dock import DockApp, DockFace, DockLayout
from tests.test_dock import FakeBoard, FakeDevice, board_state, many

pytestmark = pytest.mark.timeout(10)

KNOB1_LEFT, KNOB1_RIGHT, KNOB1_PRESS = 0xa0, 0xa1, 0x37
STRIP_SLOTS = [1, 2, 3, 4]              # the strip's four zones, as image slots
GONE = 100.0                            # a clock past every CURSOR_SHOW_S window: knob 4's glow is out


def metrics_body() -> dict:
    """Two hosts on the hub: a plain box, and one with cards and LLM seats. Neutral names — this is a public repo."""
    return {"hosts": {
        "devbox": {"latest": {"cpu": {"pct": 12, "temp_c": 44}, "mem": {"used": 8e9, "total": 32e9}, "gpus": [],
                              "net": {"rx_bps": 1000, "tx_bps": 200}},
                   "age_s": 1},
        "gpu-host": {"latest": {"cpu": {"pct": 88, "temp_c": 70},
                                "gpus": [{"index": 0, "util": 91, "mem_used": 10e9, "mem_total": 24e9,
                                          "power_w": 210}],
                                "llm": {"total": {"tok_s": 30, "duty": 50}}},
                     "age_s": 2}}}


def layout(state=None, page: int = 0, glow: bool = False) -> DockLayout:
    """A layout with the hub's body on it. ``glow`` puts knob 4's glow in front of the clock the tests use: lit, it is
    showing at GONE (the knob was touched a moment before); out of it, its time is up by then."""
    lay = DockLayout()
    lay.metrics = metrics_body()
    if state is not None:
        lay.follow(state)
    lay.metric_page = page
    if glow:                                   # knob 4 is over on row 2 and was touched a moment ago
        lay.cursor, lay.cursor_until = 2, dock.CURSOR_SHOW_S
    else:                                       # …and not since: the glow's time went out before the clock in hand
        lay.cursor, lay.cursor_until = 1, 0.0
    return lay


def zones(lay: DockLayout, state=None, t: float = GONE) -> list[DockFace]:
    """The strip's four zones as ``plan`` puts them on the dock, at the clock ``t``."""
    return [lay.plan(state, t)[slot] for slot in STRIP_SLOTS]


def texts(lay: DockLayout, state=None, t: float = GONE) -> list[str]:
    """What the strip says, one zone a line: its large line over its small ones, blanks as empty."""
    return [" / ".join([f.lines[0] if f.lines else "", *f.small]) for f in zones(lay, state, t)]


# ------------------------------------------------------------------------------------ knob 1: the pages, and back


def test_knob_one_pages_the_strip_and_wraps_and_never_tells_the_board():
    """Two hosts make three pages — the summary and one a host. A turn steps one and wraps at either end, a press is
    the summary again, and none of them sends the board anything or lights knob 4's glow."""
    state = board_state(rows=many(3))
    lay = layout(state, glow=True)                 # the knob-4 glow is up, so the strip shows the row's own face
    assert lay.n_pages(state) == 3 and lay.metric_page == 0
    assert lay.on_input(state, KNOB1_RIGHT, False, GONE) == [] and lay.metric_page == 1
    assert lay.on_input(state, KNOB1_RIGHT, False, GONE) == [] and lay.metric_page == 2      # the last host
    assert lay.on_input(state, KNOB1_RIGHT, False, GONE) == [] and lay.metric_page == 0      # …and round to summary
    assert lay.on_input(state, KNOB1_LEFT, False, GONE) == [] and lay.metric_page == 2       # …and back off it
    assert lay.on_input(state, KNOB1_PRESS, True, GONE) == [] and lay.metric_page == 0
    assert lay.on_input(state, KNOB1_RIGHT, True, GONE) == [] and lay.metric_page == 1       # a turn is no release
    assert lay.row == dock.SESSIONS and lay.cursor_until == dock.CURSOR_SHOW_S               # knob 4 untouched
    lay.metric_page = 2                                        # …and with the glow gone, the page it walked to
    lay.cursor_until = 0.0
    assert texts(lay, state) == ["gpu-host / CPU 88% / 70°C", "MEM / —/— — / ↓—/s / ↑—/s",
                                 "GPU / #0 91%", "LLM / 30 tok/s / duty 50%"]


def test_the_board_picked_hosts_are_the_only_ones_shown_and_an_older_board_shows_all():
    """`metrics_hosts` is the board's `G` choice: where it names hosts the hub has, those are the pages, and where it
    names none — an older board, or the picker never used — every host the hub has a sample from is shown."""
    state = {**board_state(rows=many(3)), "metrics_hosts": ["gpu-host"]}
    lay = layout(state, glow=True)
    assert lay.n_pages(state) == 2
    assert texts(lay, state)[0] == "gpu-host / CPU 88% MEM — / GPU 91% LLM 30 t/s / ↓—/s ↑—/s"
    older = board_state(rows=many(3))                    # no `metrics_hosts` field at all
    assert layout(older).n_pages(older) == 3


# ------------------------------------------------------------------------ what the strip shows, and when


def test_the_strip_is_the_metrics_when_the_glow_is_out_and_the_rows_own_face_while_it_is_lit():
    """The strip wears the sessions row's face only while knob 4's glow is showing on that row; once the glow goes
    out — which is what the app's `call_later` repaint is for — it is the metrics page again. The restart page keeps
    its own strip, and with no board at all it still says so: `strip` is "no board", and the page is the hub's, which
    without a body has nothing to say but "no metrics"."""
    state = board_state(rows=many(3), selected_key="laptop/claude/2")
    lit = layout(state, glow=True)                     # touched a moment ago: the glow is up, the knob on row 2
    assert lit.glowing(0.0) and not lit.glowing(GONE)  # …which is all the difference the strip can see
    assert [f.lines for f in zones(lit, state, 0.0)] == [("2 · session 2",)] * 4
    assert texts(lit, state, GONE) == ["devbox / CPU 12% MEM 25% / no GPU / ↓1.0K/s ↑200B/s",
                                       "gpu-host / CPU 88% MEM — / GPU 91% LLM 30 t/s / ↓—/s ↑—/s", "", ""]
    assert layout(state, page=1).metric_zone(state, 2, GONE).lines == ("GPU",)     # the page moved on

    start = {**board_state(rows=many(3)), "modal": "start",
             "start": {"recents": [{"title": "old run", "key": "laptop/claude/9", "marked": False}],
                       "cursor": 0, "host": "devbox"}}
    restart = layout(start)
    restart.start_step = dock.START_SESSIONS
    assert [f.lines for f in zones(restart, start, GONE)] == [("old run",)] * 4
    assert all(f.small == ("restart · on devbox",) for f in zones(restart, start, GONE))

    bare = DockLayout()                                          # and with no board at all
    assert bare.strip(None) == DockFace(lines=("no board",), dim=True)
    assert [f.lines for f in zones(bare, None)] == [("no board",)] * 4


# --------------------------------------------------------------------------- the app: a body, and the slots


async def test_a_metrics_body_sets_the_page_and_repaints_only_the_strip_slots():
    """The hub's body arrives as the app's own answer: it lands on the layout, and only the zones whose face changed
    are sent again — no key of the ten, and a second, same body sends nothing at all."""
    state = board_state(rows=many(3))
    dev, board = FakeDevice(), FakeBoard(state)
    app = DockApp(device=dev, board=board, heartbeat_s=0, clock=lambda: GONE, log=lambda m: None)
    try:
        app.refresh(state)
        assert app.layout.metrics is None
        assert len(dev.images) == 14, dev.log                    # ten keys and four zones on the first paint
        dev.log.clear()
        assert app.set_metrics(metrics_body()) == 2, dev.log      # two zones change; two blanks do not
        assert app.layout.metrics == metrics_body()
        assert [w[1] for w in dev.log if w[0] == "BAT"] == [1, 2], dev.log    # two zones, and no key of the ten
        assert dev.log.count(("STP",)) == 1 and len(dev.log) == 3, dev.log
        assert dev.images[1] != dev.images[2], dev.log
        faces = {slot: app.faces[slot] for slot in STRIP_SLOTS}
        assert [f.lines[0] for f in (faces[1], faces[2])] == ["devbox", "gpu-host"]
        assert faces[3].lines == () and faces[4].lines == (), faces
        dev.log.clear()
        assert app.set_metrics(metrics_body()) == 0, dev.log
        assert dev.log == [], "the same body painted again"
        said: list[str] = []
        gone = DockApp(device=None, board=board, heartbeat_s=0, clock=lambda: GONE, log=said.append,
                       fetch_metrics=lambda: None)
        gone._metrics_hand(None, "connection refused")
        gone._metrics_hand(None, "connection refused")
        assert said == ["hub metrics: connection refused"], said        # once, not every METRICS_S
        assert gone.layout.metrics is None, "a failed poll left the last body up"
    finally:
        await app.stop()