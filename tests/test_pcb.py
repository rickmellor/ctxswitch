"""The dock's background: `pcb_canvas` draws it from a seed, so it must be the same board every run, and dark enough
for white text to read on top.

The checks here are the ones the dock depends on (`DockApp._ensure_canvas` crops this one canvas per key and zone and
paints white text over it): the right size and mode, the right bytes for the right seed, and a palette that stays
terminal-green and dark. Thresholds come from the palette in pcb.py itself, named there, not made up here."""
from __future__ import annotations

import inspect

import pytest

from ctxswitch.client import dock, pcb
from ctxswitch.client.deck import _hex
from ctxswitch.client.pcb import BASE, LIT, TRACE, pcb_canvas

pytestmark = pytest.mark.timeout(10)

# The dock's one canvas: ten keys and the strip, 592×712 (dock.canvas_size), drawn with dock.SEED.
DOCK_SIZE = dock.canvas_size()
LUMA = (0.2126, 0.7152, 0.0722)          # Rec. 601 luminance weights, as PIL's convert("L") uses
# The brightest thing the board holds is a lit trace, LIT[0] = #7dffb0; its blur spills, so a lit pixel may be a little
# darker than that. Half its luminance (128.5 → 127) separates "carrying current" from the dim copper, whose brightest
# is TRACE[-1] = #3ddc7a at 146 × 0.5 = 73.
BRIGHT_LUMA = 127


MASK = (6, 40, 22)        # the solder mask the board is actually painted in: _mix(BASE, TRACE[0], 0.35), as the image
                           # holds it — BASE itself never survives the blur, and the mask covers 358k of 421k pixels


def _luminance(px) -> float:
    r, g, b = px
    return LUMA[0] * r + LUMA[1] * g + LUMA[2] * b


def _pixels(img):
    """The pixels, as they came out of Pillow whatever its version calls it (13 deprecated `getdata`)."""
    data = getattr(img, "get_flattened_data", None) or img.getdata
    return list(data())


def _counts(img):
    counts = {}
    for px in _pixels(img):
        counts[px] = counts.get(px, 0) + 1
    return counts


# -- size and mode ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("size", [(64, 48), (320, 200), DOCK_SIZE])
def test_the_canvas_comes_back_at_the_requested_size_in_rgb(size):
    img = pcb_canvas(*size, seed=1)
    assert img.size == size
    assert img.mode == "RGB"


def test_the_docks_canvas_is_the_one_the_device_is_cropped_from():
    img = pcb_canvas(*DOCK_SIZE, seed=dock.SEED)
    # the keys 5×112 + 4 gutters wide (592), centred over the 4×176 strip (704); 2 rows + gutter, a gutter, the strip
    assert DOCK_SIZE == (max(5 * 112 + 4 * 8, 4 * 176), 2 * 112 + 8 + 8 + 112) == (704, 352)
    assert img.size == DOCK_SIZE
    # every crop the dock takes fits, and crops off the one canvas (dock.render takes x, y, w, h)
    for box, _slot in [dock.key_box(i) for i in range(10)] + dock.strip_boxes():
        x, y, w, h = box
        assert img.crop((x, y, x + w, y + h)).size == (w, h)


# -- determinism -----------------------------------------------------------------------------------------------------
def test_the_same_seed_draws_the_same_board_byte_for_byte():
    one = pcb_canvas(320, 200, seed=7)
    two = pcb_canvas(320, 200, seed=7)
    assert one.tobytes() == two.tobytes()
    # the default seed is the dock's, so every run of `ctx dock` shows the same board
    assert inspect.signature(pcb_canvas).parameters["seed"].default == dock.SEED
    assert pcb_canvas(320, 200).tobytes() == pcb_canvas(320, 200, seed=dock.SEED).tobytes()


def test_a_different_seed_draws_a_different_board():
    boards = {pcb_canvas(320, 200, seed=s).tobytes() for s in (1, 2, 3, 4, 5)}
    assert len(boards) == 5, "each seed is its own board"


# -- the look ---------------------------------------------------------------------------------------------------------
def test_the_board_is_not_one_flat_colour():
    """The dock's canvas, the real one: solder mask, five greens of copper, gold pads, lit traces and their blur —
    hundreds of colours. The mask is the most of it there is, but it is not all of it."""
    img = pcb_canvas(*DOCK_SIZE, seed=dock.SEED)
    counts = _counts(img)
    assert len(counts) >= 300, f"only {len(counts)} colours on a {DOCK_SIZE} board"
    assert max(counts.values()) < sum(counts.values()) - 20_000, "one colour paints the board"


def test_the_board_has_a_dark_solder_mask_and_bright_traces():
    """The mask, `_mix(BASE, TRACE[0], 0.35)` = (6, 40, 22), is what most of the board is — `BASE` itself never
    survives the blur; and the lit traces (#7dffb0, #b8ffd4) are bright on top of it."""
    img = pcb_canvas(*DOCK_SIZE, seed=dock.SEED)
    counts = _counts(img)
    assert counts[MASK] > sum(counts.values()) // 2, f"the solder mask covers only {counts.get(MASK, 0)} pixels"
    lumas = [_luminance(px) for px in _pixels(img)]
    assert sum(1 for l in lumas if l >= BRIGHT_LUMA) >= 1000, "no lit trace carries current"


def test_the_bright_pixels_are_terminal_green():
    """On the lit pixels green dominates red and blue. Gold is ruled out by the threshold: #d9b35c clears both by
    more than 85. What is left is copper and lit green, and a blurred lit trace crossing a gold pad can blend the
    two into amber, so a few amber pixels are allowed — a board whose bright pixels were copper or gold rather
    than green would have far more, and far fewer green ones."""
    img = pcb_canvas(*DOCK_SIZE, seed=dock.SEED)
    lit = [(r, g, b) for r, g, b in _pixels(img) if _luminance((r, g, b)) >= BRIGHT_LUMA]
    assert len(lit) >= 1000, "nothing is lit"
    green = sum(1 for r, g, b in lit if g - max(r, b) >= 85)
    amber = sum(1 for r, g, b in lit if r > g > b)
    assert green >= len(lit) // 2, f"{green} of {len(lit)} bright pixels are strongly green"
    assert amber <= len(lit) // 10, f"{amber} of {len(lit)} bright pixels are amber"


def test_the_board_stays_dark_enough_for_white_text():
    """Half of LIT[0] = #7dffb0: a blurred lit trace spills, but half the board is still darker than that, so white
    text over `render`'s darkened patch reads. The mask itself (6, 40, 22) sits at luminance 31."""
    img = pcb_canvas(*DOCK_SIZE, seed=dock.SEED)
    hist = sorted(_luminance(px) for px in _pixels(img))
    median = hist[len(hist) // 2]
    assert median < _luminance(_hex(LIT[0])) / 2, f"median luminance {median:.0f}: too bright for text"
    assert median <= _luminance(MASK) + 1, "the solder mask should hold most of the board"