"""The Stream Dock's background: a cyberpunk PCB in terminal greens, drawn from a seed.

`ctx dock` paints ten keys and a strip over one board, and the look asked for is a circuit board: dark green-black
solder mask, copper traces in greens of varying brightness, vias and pads, and a few traces carrying current. It is
drawn, not stored — no binary asset in the repo — and deterministically: the same seed is the same board, so every
run of `ctx dock` shows the same face and a test can compare against itself.

The canvas covers the whole face (keys, gutters and strip alike), which is what lets a trace run on from one key's
tile to the next and across onto the strip: the driver crops it per key and per zone, so what leaves one tile's edge
arrives at its neighbour's. Everything comes from ``random.Random(seed)`` and nothing else, so the result depends on
the seed and the size alone."""
from __future__ import annotations


import random

from ctxswitch.client.deck import _hex

BASE = "#03140b"                    # the solder mask: dark green-black, dark enough for white text to read
TRACE = ("#0c4a26", "#136b36", "#1b8f45", "#27b35a", "#3ddc7a")    # copper, dim to bright
LIT = ("#7dffb0", "#b8ffd4")        # a trace carrying current
PAD = "#d9b35c"                     # gold: a bare solder point
GRID = 4                            # every straight run starts and stops on this grid: crops line up
STEP = 12                           # the leg a 45° bend takes, in pixels


def pcb_canvas(width: int, height: int, seed: int = 20261204):
    """One canvas ``width``×``height`` pixels of circuit board, the same every time for the same seed."""
    from PIL import Image, ImageChops, ImageDraw, ImageFilter

    width, height = int(width), int(height)
    rnd = random.Random(seed)
    base = Image.new("RGB", (width, height), BASE)
    board = Image.new("RGB", (width, height), BASE)
    glow = Image.new("RGB", (width, height), 0)
    d = ImageDraw.Draw(board)
    g = ImageDraw.Draw(glow)

    for _ in range(max(8, (width * height) // 22000)):        # empty ground pour: faint, wide, straight
        _trace(d, rnd, width, height, _hex(_mix(BASE, TRACE[0], 0.35)), 2)

    for _ in range(max(6, (width * height) // 30000)):        # footprints: little gold squares
        x, y = _snap(rnd.randrange(8, max(9, width - 8))), _snap(rnd.randrange(8, max(9, height - 8)))
        s = rnd.choice((3, 4, 5))
        d.rectangle((x - s, y - s, x + s, y + s), outline=_hex(PAD), fill=_mix(BASE, PAD, 0.35))
        _via(d, x, y, BASE, PAD, r=1)

    for _ in range(max(4, (width * height) // 16000)):        # traces, in greens of varying brightness
        x = _snap(rnd.randrange(width))
        y = _snap(rnd.randrange(height))
        colour = TRACE[rnd.randrange(len(TRACE))]
        p = _trace(d, rnd, width, height, colour, rnd.choice((2, 2, 2, 3)), start=(x, y))
        _via(d, x, y, BASE, TRACE[rnd.randrange(len(TRACE))], r=3)
        if p is not None:
            _via(d, *p, BASE, TRACE[rnd.randrange(len(TRACE))], r=3)

    for _ in range(max(2, (width * height) // 60000)):        # the lit ones: bright on the board, bloomed over it
        colour = LIT[rnd.randrange(len(LIT))]
        _trace(g, rnd, width, height, _mix("#000000", colour, 0.55), 3, lit=True)
        _trace(d, rnd, width, height, colour, 2, lit=True)

    bloom = glow.filter(ImageFilter.GaussianBlur(3))
    return ImageChops.add(base, ImageChops.add(board, bloom))


def _via(d, x: int, y: int, hole: str, ring: str, r: int = 4):
    """A via: a ring of copper with the hole through it."""
    d.ellipse((x - r, y - r, x + r, y + r), fill=hole, outline=_hex(ring), width=1)
    if r > 1:
        d.ellipse((x - 1, y - 1, x + 1, y + 1), fill=_hex(ring))


def _mix(c1: str, c2: str, a: float) -> str:
    one, two = _hex(c1), _hex(c2)
    return "#%02x%02x%02x" % tuple(round(x + (y - x) * a) for x, y in zip(one, two))


def _trace(d, rnd: random.Random, width: int, height: int, colour, thick: int, start: tuple[int, int] | None = None,
           lit: bool = False) -> tuple[int, int] | None:
    """One trace: a run along an axis, a 45° bend, another run — up to four runs, each on the grid so crops line up.
    Returns where it ended, so a via can sit on it; None when it left the board at once."""
    x, y = start if start is not None else (_snap(rnd.randrange(width)), _snap(rnd.randrange(height)))
    for _ in range(rnd.randrange(2, 5)):
        x, y = _walk(d, x, y, *_dir(rnd, width, height, x, y), rnd.choice((24, 40, 64, 96, 140)),
                     width, height, colour, thick, lit)
        if rnd.random() < 0.6:                               # the bend, then a run off at 45° to the last
            leg = STEP if rnd.random() < 0.5 else STEP * 2
            bx, by = _clamp(x + leg, width), _clamp(y + leg, height)
            _line(d, x, y, bx, by, colour, thick, lit)
            x = bx
            y = by
    return x, y


def _line(d, x0: int, y0: int, x1: int, y1: int, colour, thick: int, lit: bool = False):
    d.line((x0, y0, x1, y1), fill=colour, width=thick, joint="curve")
    if lit:                                                 # a lit trace carries a dimmer halo of its own
        d.line((x0, y0, x1, y1), fill=_mix("#000000", colour, 0.35), width=thick + 4)


def _dir(rnd: random.Random, width: int, height: int, x: int, y: int) -> tuple[int, int]:
    """The way a run goes, picked to keep it on the board rather than wandering off its edge."""
    horizontal = rnd.random() < 0.5
    if horizontal and x < width * 0.15:
        return 1, 0
    if horizontal and x > width * 0.85:
        return -1, 0
    if not horizontal and y < height * 0.15:
        return 0, 1
    if not horizontal and y > height * 0.85:
        return 0, -1
    return ((1 if rnd.random() < 0.5 else -1, 0) if horizontal
            else (0, 1 if rnd.random() < 0.5 else -1))


def _walk(d, x: int, y: int, dx: int, dy: int, length: int, width: int, height: int, colour, thick: int,
          lit: bool = False):
    nx = _clamp(x + dx * length, width)
    ny = _clamp(y + dy * length, height)
    if (nx, ny) != (x, y):
        _line(d, x, y, nx, ny, colour, thick, lit)
    return nx, ny


def _clamp(v: int, limit: int) -> int:
    return int(min(max(v, 0), limit - 1))


def _snap(v: int) -> int:
    return int(round(v / GRID) * GRID)


