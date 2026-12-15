"""The board's CPU/GPU panel: what the hosts doing the work last said about their silicon, in words.

Pure rendering — ``panel_text`` takes one host's entry straight out of the hub's GET /v1/metrics body (``latest``,
``age_s``, ``history``) and says it in two lines plus one per GPU (plus a NET row under the memory, for a host whose
collector reads its NIC, and an LLM row plus one line per LLM seat for a host that scrapes them), nothing wider than
the pane, and ``plan_heights`` decides which of several hosts get which of the lines the panel is allowed. Beside the
hosts the body also carries the rig-wide ``agents`` block — one row an account, from the agents' own transcripts —
which one host's block shows, once. The collector and the hub's
side of this are elsewhere; a board on an older hub simply gets an exception and says so.

Unknown values print "—", never a guess. Nothing here assumes a number of GPUs: 10 cards is 10 lines, and the
caller trims what doesn't fit in half the board's height.
"""
from __future__ import annotations

import re

from rich.text import Text
from textual.screen import ModalScreen
from textual.widgets import Static

SPARK = "▁▂▃▄▅▆▇█"                       # one character per sample, 0..100 scaled across the eight
BAR_W = 15                                 # the widest a bar ever gets
GB = 1 << 30                                 # GiB, as btop and nvidia-smi count VRAM and RAM
DASH = "—"


def level_style(pct: float | None) -> str:
    """Green under 50, yellow under 80, red from there: bars, their percent, and the sparklines."""
    if pct is None:
        return "dim"
    return "green" if pct < 50 else "yellow" if pct < 80 else "red"


def temp_style(t: float | None) -> str:
    """Temps ride dim until they're worth looking at, yellow at 85, red past that."""
    if t is None:
        return "dim"
    return "dim" if t < 70 else "yellow" if t < 85 else "red"


def vram_style(pct: float | None) -> str:
    if pct is None:
        return ""
    return "red" if pct >= 97 else "yellow" if pct >= 90 else ""


def cpu_model(model: str) -> str:
    """A CPU's marketing name, without the noise: no vendor prefix, no (R)/(TM), no "12-Core Processor" tail."""
    m = re.sub(r"^\s*(?:AMD|Intel)\s*", "", str(model or "").strip())
    m = re.sub(r"\((?:R|TM|C)\)", " ", m)
    m = re.sub(r"[\s-]*\d+[\s-]*(?:Core|Cores|CPU)\s*(?:Processors?)?\s*$", "", m, flags=re.I)
    return re.sub(r"\s+", " ", m).strip()


def gpu_name(g: dict) -> str:
    """Short as it reads on the board: NVIDIA's prefix and GeForce go, AMD's name stays as the collector sent it."""
    n = str(g.get("name") or "").strip()
    if str(g.get("vendor") or "").lower() == "nvidia":
        for p in ("NVIDIA Corporation ", "NVIDIA ", "GeForce ", " Generation", " Laptop GPU"):
            n = n.replace(p, " ").strip()           # "RTX 2000 Ada Generation Laptop GPU" -> "RTX 2000 Ada"
        n = re.sub(r"\s+", " ", n)
    return n or "GPU"


def _bar(pct: float | None, width: int) -> Text:
    filled = 0 if pct is None else min(width, round(max(0.0, min(100.0, float(pct))) * width / 100))
    return Text("█" * filled + "░" * (width - filled), style=level_style(pct))


def _spark(vals: list, n: int) -> Text:
    """A GPU's own history as one run of characters (no gaps), the last value's level colouring the lot."""
    vals = [v for v in (vals or []) if isinstance(v, (int, float))][-max(0, n):]
    return Text("".join(SPARK[min(7, max(0, int(round(float(v) * 7 / 100))))] for v in vals) or DASH,
                style=level_style(vals[-1] if vals else None))


# The thread strip's colours: the HUE says which physical core (blue for the first, red for the last, evenly
# between), the SATURATION says how busy the thread is (a floor keeps an idle core's hue visible, so the segments
# don't vanish on a quiet box), and the lightness is fixed so every hue stands out from the background the same.
CORE_HUES = (240.0, 0.0)                      # degrees: first core, last core
CORE_SAT = (0.25, 1.0)                        # saturation at 0% and at 100% utilization
CORE_LIGHT = 0.55


def core_colour(core: int, cores: int, util: float) -> str:
    """The rich colour of one thread in the strip: its core's hue, saturated by its utilization (0..100)."""
    import colorsys
    first, last = CORE_HUES
    hue = first if cores <= 1 else first + (last - first) * core / (cores - 1)
    u = min(100.0, max(0.0, float(util))) / 100.0
    sat = CORE_SAT[0] + (CORE_SAT[1] - CORE_SAT[0]) * u
    r, g, b = colorsys.hls_to_rgb(hue / 360.0, CORE_LIGHT, sat)
    return f"rgb({round(r * 255)},{round(g * 255)},{round(b * 255)})"


def _core_strip(threads: list, core_of) -> tuple[Text, str] | None:
    """The thread strip and its core-count label: one character a thread, its height the thread's utilization,
    grouped by the physical core it runs on (``core_of``, from the collector) and coloured by :func:`core_colour`,
    so a core's threads share a hue and the cores read as segments. Without a usable ``core_of`` the threads keep
    /proc/stat order in the level colours, unlabelled. None when there are no threads."""
    if not threads:
        return None
    glyph = lambda v: SPARK[min(7, max(0, int(round(float(v) * 7 / 100))))]
    if not (isinstance(core_of, list) and len(core_of) == len(threads) and all(isinstance(c, int) for c in core_of)):
        return Text.assemble(*[(glyph(v), level_style(float(v))) for v in threads]), ""
    by_core: dict[int, list] = {}
    for v, c in zip(threads, core_of):
        by_core.setdefault(c, []).append(v)
    t = Text()
    for n, c in enumerate(sorted(by_core)):
        for v in by_core[c]:
            t.append(glyph(v), style=core_colour(n, len(by_core), v))
    return t, f"{len(by_core)}c"


def preview_core_strip() -> None:
    """``python -m ctxswitch.client.tui.metrics_panel``: the strip of a 12-core/24-thread box at four loads."""
    from rich.console import Console
    con, co = Console(), list(range(12)) * 2
    for name, util in (("idle", [2.0] * 24), ("light", [8.0, 15.0, 30.0, 5.0] * 6),
                       ("mixed", [95.0, 10.0, 50.0, 2.0, 70.0, 20.0, 100.0, 5.0, 35.0, 60.0, 15.0, 85.0] * 2),
                       ("busy", [80.0, 90.0, 100.0] * 8)):
        strip, label = _core_strip(util, co)
        con.print(Text.assemble((f"{name:<6}", "bold"), " ", strip, (f" {label}", "dim")))


HEAD_BG = "on grey23"                      # behind each host's title line, the full pane width: where a machine starts


def header_band(t: Text, width: int) -> Text:
    """A host's title line as a band: padded to the pane's width and laid on HEAD_BG, under its own colours, so the
    hosts stacked in one panel read as separate blocks."""
    t = t.copy()[:width]
    t.pad_right(max(0, width - len(t.plain)))
    t.stylize(HEAD_BG)
    return t


def _head(parts: list[tuple[str, str]], width: int, warn: tuple[str, str] | None = None) -> Text:
    """The first line, fitted by dropping parts from the right. A stale host keeps saying so: the load, clock and
    temperature go before the warning does, and the warning only goes when there's no room beside the name."""
    t = Text()
    for with_warn, keep in [(True, k) for k in range(len(parts), 0, -1)] + [(False, k) for k in range(len(parts), 0, -1)]:
        shown = [*parts[:keep], warn] if (with_warn and warn) else parts[:keep]
        t = Text()
        for i, (s, style) in enumerate(shown):
            t.append((" · " if i else "") + s, style)
        if len(t.plain) <= width:
            return t
    return t[:width]                                          # a pane narrower than the host's name


def label_cols(gpus: list, width: int) -> tuple[int, int]:
    """(number width, name width) of the GPU labels — "#10", "RTX 4080" — so every bar on a panel starts in one
    column; the CPU label is padded to the same. Several hosts stacked take the max of theirs (hosts_text)."""
    bar_w, nspark = _bar_w(width), _nspark(width)
    room = max(4, width - 34 - bar_w - 5)          # names before history: the sparkline gives ground first
    idx_w = max((len(f"#{g.get('index', i)}") for i, g in enumerate(gpus)), default=0)
    name_w = max((len(((gpu_name(g)[:14] or "GPU")[:room].strip() or "GPU")) for g in gpus), default=0)
    return idx_w, name_w


def _bar_w(width: int) -> int:
    return max(6, min(BAR_W, width // 6))        # scaled with the pane: 10 wide at the board's usual 60 columns


def _nspark(width: int) -> int:
    return max(5, min(12, (width - 44) // 2))    # room for the history grows with the pane


def agent_rows(agents) -> list:
    """The agent rows, whether handed the hub's whole ``agents`` block (``hosts_text``, straight out of the body) or
    the list of rows itself (``panel_text``), in the order they're listed (which is by name). Absent, empty or a hub
    that predates them is no rows at all — and nothing else on the board changes."""
    rows = agents.get("rows") if isinstance(agents, dict) else agents
    return [r for r in (rows or []) if isinstance(r, dict)]


def panel_text(host: str, entry: dict, width: int, more: int = 0, cols: tuple[int, int] | None = None,
               agents: list | None = None) -> Text:
    """One host's entry ({"latest", "age_s", "history"}) as text no line of which is wider than ``width``.

    ``agents`` is the rig-wide agent rows (what :func:`agent_rows` answers), which belong to one host's block —
    whoever's showing them passes the list, everyone else passes nothing. They sit under the LLM seat rows, or under
    MEM when this host has no LLM rows, and are the same rows in the same columns: an account's tok/s, its history,
    its min/avg/max per reply and its duty.

    ``more`` is for a panel too short for every line: the caller says how many it left out (what fits_height
    answers), those lines are left off — the cards first, then the agent rows, last first, then the LLM seat rows,
    last first, then the LLM row — and one dim line counts them, "+N more GPUs" while they were all cards,
    "+N more lines" once anything else went too."""
    entry = entry or {}
    latest = entry.get("latest") or {}
    hist = entry.get("history") or {}
    age = entry.get("age_s")
    cpus = latest.get("cpu") or {}
    mem = latest.get("mem") or {}
    gpus = latest.get("gpus") or []
    pct = cpus.get("pct")
    pct = float(pct) if isinstance(pct, (int, float)) else None

    parts: list[tuple[str, str]] = [(str(host or "?"), "bold")]
    model = cpu_model(cpus.get("model") or "")
    if model:
        parts.append((model, "dim"))
    mhz = cpus.get("mhz")
    if isinstance(mhz, (int, float)):
        parts.append((f"{float(mhz) / 1000:.1f} GHz", "dim"))
    temp = cpus.get("temp_c")
    if isinstance(temp, (int, float)):
        parts.append((f"{float(temp):.0f}°C", temp_style(float(temp))))
    load = [v for v in (cpus.get("load") or []) if isinstance(v, (int, float))]
    if load:
        parts.append(("load " + " ".join(f"{float(v):.2f}" for v in load), "dim"))
    warn = (f"stale {int(round(float(age)))}s", "yellow") if isinstance(age, (int, float)) and float(age) > 10 else None
    lines = [header_band(_head(parts, width, warn), width)]

    bar_w = _bar_w(width)
    idx_w, name_w = cols or label_cols(gpus, width)     # the CPU's bar and percent sit in the GPUs' columns
    label = "CPU".ljust(idx_w + 1 + name_w if idx_w else 4)
    head = Text.assemble((label, "bold"), " ", _bar(pct, bar_w), " ",
                         (f"{pct:>3.0f}%" if pct is not None else DASH.rjust(4), level_style(pct)))
    cores = [v for v in (cpus.get("cores") or []) if isinstance(v, (int, float))]
    # the thread strip (btop's view of the box) when it fits: a 64-core box in a 44-column pane loses it. It is
    # a snapshot of every thread NOW, not a history: with the topology, a physical core's threads sit side by side
    # and every other core is shaded, so a 12-core/24-thread box reads as 12 segments; "12c" says so when it fits.
    strip = _core_strip(cores, cpus.get("core_of"))
    if strip is not None and len(head.plain) + 1 + len(strip[0].plain) <= width:
        head.append(" ")
        head.append_text(strip[0])
        if strip[1] and len(head.plain) + len(strip[1]) + 1 <= width:
            head.append(" " + strip[1], style="dim")
    lines.append(head[:width])
    # memory on its own row, its bar and percent in the same columns as the CPU's and the cards'
    used, total = mem.get("used"), mem.get("total")
    have = isinstance(used, (int, float)) and isinstance(total, (int, float)) and total
    mpct = float(used) / float(total) * 100 if have else None
    row = Text.assemble(("MEM".ljust(len(label)), "bold"), " ", _bar(mpct, bar_w), " ",
                        (f"{mpct:>3.0f}%" if mpct is not None else DASH.rjust(4), vram_style(mpct) if have else "dim"))
    row.append(f" {float(used) / GB:.0f}/{float(total) / GB:.0f}G" if have else f" {DASH}/{DASH}G", style="dim")
    lines.append(row[:width])
    # the NIC on its own row under the memory: one of the lines a shown host always keeps (``fixed_lines``), as MEM
    # is, so a short panel never cuts it and ``line_count`` doesn't count it
    net = latest.get("net")
    if isinstance(net, dict):
        lines.append(_net_line(net, hist.get("net"), _nspark(width), width, len(label)))

    # an LLM row and one per seat, between the memory and the cards, when this host's collector lists llm_seats
    llm = latest.get("llm") if isinstance(latest.get("llm"), dict) else {}
    seats = [s for s in (llm.get("seats") or []) if isinstance(s, dict)]
    hist_llm = hist.get("llm") or {}
    nspark = _nspark(width)
    rows = agent_rows(agents)
    # what a height too short cut from the END: the cards first, then the agent rows last-first, then the seats
    # last-first, then the LLM row itself
    cut_gpu, cut_agent, cut_seat, cut_agg = min(more, len(gpus)), 0, 0, 0
    if more > cut_gpu:
        cut_agent = min(more - cut_gpu, len(rows))
        if more > cut_gpu + cut_agent:
            cut_seat = min(more - cut_gpu - cut_agent, len(seats))
            cut_agg = 1 if more > cut_gpu + cut_agent + cut_seat else 0
    if seats:
        if not cut_agg:
            lines.append(_llm_line("LLM", llm.get("total"), hist.get("llm_total"), nspark, width, len(label)))
        for s in seats[:max(0, len(seats) - cut_seat)]:
            name = str(s.get("name") or "?")
            lines.append(_llm_line(name[:len(label)], s, hist_llm.get(name), nspark, width, len(label)))
    # the agent rows, under the seats when there are any, under the memory when this host has no LLM rows: the same
    # columns, the label the account's name cut to the CPU label's width (an agent row has no "up", so never "down")
    for r in rows[:max(0, len(rows) - cut_agent)]:
        name = str(r.get("name") or "?")
        lines.append(_llm_line(name[:len(label)], r, r.get("history"), nspark, width, len(label)))
    for i, g in enumerate(gpus[:max(0, len(gpus) - cut_gpu)]):
        idx = g.get("index")
        idx = i if not isinstance(idx, int) else idx
        lines.append(_gpu_line(idx, g, (hist.get("gpus") or {}).get(str(idx)) or [], bar_w, nspark, width, name_w, idx_w))
    if more:
        word = "GPUs" if cut_gpu == more else "lines"
        lines.append(Text(f"+{more} more {word} (widen or close the detail)", "dim")[:width])
    return Text("\n").join(lines)


def _llm_line(label: str, stats: dict | None, hist: list | None, nspark: int, width: int, lab_w: int) -> Text:
    """One LLM row: tok/s now, its history, then min/avg/max and duty, every field a fixed width so the rows line
    up with each other. A seat that's down says only that. As with a card, a narrow pane gives ground from the
    right — a shorter sparkline first, then the min/avg/max, then the duty — and is never wider than the pane."""
    stats = stats if isinstance(stats, dict) else {}
    if stats.get("up") is False:                              # a seat that's down says that, and nothing else
        return Text.assemble((label.rstrip(), "bold"), "  ", ("down", "yellow"))[:width]
    lead = Text.assemble((label.ljust(lab_w), "bold"), " ", (_num(stats.get("tok_s"), 5, "tok/s"),
                                                              "bold" if _f(stats.get("tok_s")) else "dim"))
    # fixed widths, so every LLM row is as long as the next and the history, the three rates and the duty all sit in
    # one column. Listed in the order they give ground: a narrow pane loses the min/avg/max before it loses the duty.
    tail = [Text(f" {DASH:>4}/{DASH:>4}/{DASH:>4}", "dim") if all(_f(stats.get(k)) is None for k in ("min", "avg", "max"))
            else Text(f" {_num(stats.get('min'), 4)}/{_num(stats.get('avg'), 4)}/{_num(stats.get('max'), 4)}", "dim"),
            Text(f" duty {DASH.rjust(3)}%", "dim") if _f(stats.get("duty")) is None
            else Text(f" duty {_num(stats.get('duty'), 3)}%", style=level_style(_f(stats.get("duty"))))]
    for drop in range(3):                                   # the spark shortens first, then min/avg/max, duty last
        for n in range(nspark, 0, -1):
            spark = _llm_spark(hist, n, stats.get("max"))   # a seat with less history is padded on its left
            t = Text.assemble(lead, " ", " " * (n - len(spark.plain)), spark, *tail[drop:])
            if len(t.plain) <= width:
                return t
    return Text.assemble(lead, *tail)[:width]


def _net_line(net: dict, hist: list | None, nspark: int, width: int, lab_w: int) -> Text:
    """One NET row: the host's aggregate traffic — its history as a sparkline, then what it is sending and receiving
    right now, both dim and a fixed 8 wide so the arrows line up with the rows below. A host with no history yet has
    a flat line, and a NIC the collector couldn't read says only that. As elsewhere, a narrow pane gives ground
    from the right — a shorter sparkline first, then the two rates — and the line is never wider than the pane."""
    lead = Text.assemble(("NET".ljust(lab_w), "bold"), " ")
    tail = Text(f" ↓{_rate(_f(net.get('rx_bps')))} ↑{_rate(_f(net.get('tx_bps')))}", style="dim")
    for drop in range(2):                                   # the spark shortens first, then the rates go
        for n in range(nspark, 0, -1):
            spark = _llm_spark(hist, n, None)               # scaled to this line's own peak, not to any top value
            t = Text.assemble(lead, spark, *(()) if drop else (" ", tail))
            if len(t.plain) <= width:
                return t
    return Text.assemble(lead)[:width]


def _rate(bps: float | None) -> str:
    """Bytes per second in a fixed 8 columns — "  0.0K/s", "  1.2M/s" — 1 K = 1000 B, as a NIC counts, not GiB; a
    NIC that reported nothing is a dash in the same width, so the arrows next to it never move."""
    v = _f(bps)
    if v is None:
        return (DASH + "/s").rjust(8)
    for div, letter in ((1000 ** 3, "G"), (1000 ** 2, "M"), (1000, "K")):     # the widest that still fits
        if abs(v) >= div:
            return f"{v / div:>5.1f}{letter}/s"
    return f"{v:>5.1f}B/s"


def _llm_spark(hist: list | None, n: int, top) -> Text:
    """A seat's tok/s history as one run of characters, its last value's level colouring the lot — as a card's, but
    scaled to 0..100 against the fastest interval it ever had (the row's own max when that is bigger), so a seat
    topping out at 240 tok/s fills the block as full as a card at 100% does. Nothing to scale by — no history yet,
    or a window that never generated — is the bottom block, and a short run is padded out by the row."""
    vals = [float(v) for v in (hist or []) if isinstance(v, (int, float))][-max(0, n):]
    peak = max([_f(top) or 0.0, *vals]) if vals or _f(top) else 0.0
    if not vals:
        return Text(SPARK[0] * max(0, n), style="dim")
    if peak <= 0:                                             # it never generated: the bottom block, in its own green
        return Text(SPARK[0] * len(vals), style=level_style(0.0))
    return Text("".join(SPARK[min(7, max(0, int(round(v * 7 / peak))))] for v in vals),
                style=level_style(min(100.0, max(0.0, vals[-1] * 100 / peak))))


def _f(v) -> float | None:
    """The number when there is one, else None — so a null prints its dash and a zero its 0."""
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _num(v: float | None, w: int, unit: str = "") -> str:
    """A number right-aligned in its own width, a dash in the same width when the collector has no answer."""
    return (f"{v:>{w}.0f}" if v is not None else DASH.rjust(w)) + (f" {unit}" if unit else "")


def _gpu_line(idx: int, g: dict, hist: list, bar_w: int, nspark: int, width: int, name_w: int = 0,
              idx_w: int = 0) -> Text:
    """One card: its name, a util bar and percent, its history, then VRAM, temperature and power. A pane too narrow
    for the lot gives ground from the right — a shorter sparkline first, then power, temperature, VRAM — so a line
    is never wider than the pane and never cuts a name in half."""
    util = g.get("util")
    util = float(util) if isinstance(util, (int, float)) else None
    room = max(4, width - 34 - bar_w - 5)          # names before history: the sparkline gives ground first
    name = ((gpu_name(g)[:14] or "GPU")[:room].strip() or "GPU").ljust(min(name_w, room))
    lead = Text.assemble((f"#{idx}".ljust(idx_w), "bold"), " ", (name, ""), " ", _bar(util, bar_w), " ",
                         (f"{util:>3.0f}%" if util is not None else DASH.rjust(4), level_style(util)))
    gu, gt = g.get("mem_used"), g.get("mem_total")
    have_vram = isinstance(gu, (int, float)) and isinstance(gt, (int, float)) and gt
    vstyle = vram_style(float(gu) / float(gt) * 100) if have_vram else "dim"
    # fixed widths, so every card's line is as long as the next and the sparkline, VRAM, °C and W line up in
    # columns: a 3.4 GiB card next to a 29.6 GiB one, a 9 W idler next to a 271 W one
    tail = [Text(f" {DASH:>4}/{DASH:>4}G", "dim") if not have_vram else
            Text(f" {float(gu) / GB:>4.1f}/{float(gt) / GB:>4.1f}G", style=vstyle),
            Text(f" {DASH:>2}°C", "dim"), Text(f" {DASH:>5}W", "dim")]
    for pos, key, unit in ((1, "temp_c", "°C"), (2, "power_w", "W")):
        v = g.get(key)
        if isinstance(v, (int, float)):
            v = float(v)
            tail[pos] = Text(f" {v:>2.0f}°C" if unit == "°C" else f" {v:>5.1f}W",
                             style=temp_style(v) if unit == "°C" else vstyle)
    for drop in range(4):                                   # what goes first is the last thing on the line
        for n in range(nspark, 0, -1):
            spark = _spark(hist, n)                         # a card with less history is padded on its left
            t = Text.assemble(lead, " ", " " * (n - len(spark.plain)), spark, *tail[:len(tail) - drop])
            if len(t.plain) <= width:
                return t
    return Text.assemble(lead, *tail)[:width]


def fits_height(entry: dict, height: int) -> tuple[int, int]:
    """How many of one host's GPU and LLM lines fit in a panel on a board ``height`` lines tall, and how many that
    leaves out — :func:`plan_heights` for the single-host case, which is what a board that picked no hosts shows."""
    n = line_count(entry)
    per, _ = plan_heights([n], height, [fixed_lines(entry)])
    shown = per[0] if per and per[0] is not None else 0
    return shown, n - shown


def pick_host(hosts: dict, configured: str, this_host: str) -> str | None:
    """Which host the panel shows: the configured one when it reports; else the one with the most GPUs in its last
    sample (this host wins a tie, otherwise alphabetical); nothing at all when no host has reported."""
    if not hosts:
        return None
    if configured in hosts:
        return configured
    best = lambda h: len((((hosts.get(h) or {}).get("latest") or {}).get("gpus")) or [])  # noqa: E731
    top = max(best(h) for h in hosts)
    if top and this_host in hosts and best(this_host) == top:
        return this_host
    return min((h for h in hosts if best(h) == top), key=lambda h: (0 if h == this_host else 1, h))


def gpu_count(entry: dict) -> int:
    """How many cards a host's last sample named — what the G picker counts after its name."""
    return len((((entry or {}).get("latest") or {}).get("gpus")) or [])


def llm_lines(entry: dict) -> int:
    """How many LLM lines a host's last sample asks for: its LLM row plus one a seat, or none at all when its
    collector has no ``llm_seats`` to scrape (the sample then carries no "llm" key, as it always did)."""
    llm = ((entry or {}).get("latest") or {}).get("llm")
    seats = llm.get("seats") if isinstance(llm, dict) else None
    return 1 + len(seats or []) if seats else 0


def line_count(entry: dict) -> int:
    """The lines a host's block costs beyond its title, CPU and MEM: one a card, plus the LLM row and its seats."""
    return gpu_count(entry) + llm_lines(entry)


FIXED = 3                                       # lines every shown host keeps: title, CPU, MEM


def fixed_lines(entry: dict) -> int:
    """The lines a shown host always keeps: title, CPU and MEM, plus NET when its collector reads the NIC (an older
    one sends no "net" and gets no row)."""
    return FIXED + (1 if isinstance(((entry or {}).get("latest") or {}).get("net"), dict) else 0)


def plan_heights(counts: list[int], height: int, fixed: list[int] | None = None) -> tuple[list[int | None], int]:
    """Which of several stacked hosts get which of the lines a panel on a board ``height`` lines tall may take.

    ``counts`` is one entry per host, in sorted order, holding what :func:`line_count` says of it — card lines plus
    the LLM row and its seat rows; the answer is ``(per, more_hosts)``, one entry per host the same way round: how
    many of that host's lines fit, or ``None`` for a host the panel has no room for at all, plus how many hosts
    that left out.

    The panel may take no more than half the board and one of those lines is its border. What every host shown keeps
    is its three lines — the title, CPU and memory lines — so the hosts that fit at all are however many of those
    pairs fit, last ones dropped first (``more_hosts``). The lines left over go out host by host in that same
    sorted order. A host that lost some of them ends with a "+N more" line, which itself costs a line, so lines go
    back from the last host with any until the whole lot, the "+N more" lines included, is inside the height.
    Nothing the answer promises can exceed it.
    """
    counts = [int(c) if isinstance(c, (int, float)) else 0 for c in (counts or [])]
    fixed = list(fixed) if fixed else [FIXED] * len(counts)       # per host: title, CPU, MEM (+ NET), see fixed_lines
    room = max(0, (height or 0) // 2 - 1)
    fit = 0
    while fit < len(counts) and sum(fixed[:fit + 1]) <= room:
        fit += 1
    for keep in range(fit, -1, -1):                                # hosts whose fixed lines fit
        per = [0] * keep
        used = sum(fixed[:keep])
        for i in range(keep):                                      # the cards, host by host, sorted
            take = min(counts[i], max(0, room - used))
            per[i], used = take, used + take
        def total() -> int:                                        # every line the panel would hold, "+N more" ones too
            return (sum(fixed[:keep]) + sum(per) + sum(1 for i in range(keep) if per[i] < counts[i])
                    + (1 if len(counts) > keep else 0))
        while total() > room and any(per):                         # a "+N more GPUs" line costs a line too
            j = max(i for i in range(keep) if per[i])
            per[j] -= 1
        if total() <= room:
            return per + [None] * (len(counts) - keep), len(counts) - keep
    return [None] * len(counts), len(counts)


def hosts_text(hosts: dict, chosen: list[str], width: int, height: int,
               configured: str = "", this_host: str = "", agents: dict | None = None) -> Text:
    """The chosen hosts stacked in the panel, sorted: each its own :func:`panel_text` block, and one dim line for a
    host the hub has no sample from — it stopped reporting, or never had ``metrics_every`` set.

    An empty ``chosen`` is the old automatic choice: the one host :func:`pick_host` picks from the hub's body, its
    ``configured`` name and ``this_host`` breaking a tie. The panel may take half the board's ``height`` at most;
    :func:`plan_heights` says how that splits between the hosts, and each one that lost lines gets the ``more``
    count that :func:`panel_text` turns into its "+N more GPUs" or "+N more lines" line.

    ``agents`` is the hub's rig-wide "agents" block. Its rows are not a host's — every host's sessions of an account
    merge into one row — so they print once, in the first rendered host whose latest sample has LLM seats, or in the
    first rendered host when none does, and only that host counts them in its lines."""
    hosts = hosts or {}
    if not hosts:
        return Text(METRICS_NONE_MSG, "dim")
    names = sorted(chosen) if chosen else [pick_host(hosts, configured, this_host)]
    rows = agent_rows(agents)
    carrier = next((n for n in names if n in hosts and llm_lines(hosts[n] or {})), None)
    if carrier is None:
        carrier = next((n for n in names if n in hosts), None)
    counts = [line_count(hosts.get(n) or {}) + (len(rows) if n == carrier else 0) for n in names]
    every = [label_cols(((hosts.get(n) or {}).get("latest") or {}).get("gpus") or [], width) for n in names]
    cols = (max((c[0] for c in every), default=0), max((c[1] for c in every), default=0))   # one column, all hosts     # a host the hub never heard of counts no cards:
    plan, more_hosts = plan_heights(counts, height, [fixed_lines(hosts.get(n) or {}) for n in names])             # its one dim line is cheaper than a block of them
    parts = []
    for name, shown, count in zip(names, plan, counts):
        if shown is None:
            continue
        if name not in hosts:                                      # one dim line says the whole host
            parts.append(header_band(Text(f"{name} · no samples (is metrics_every set on it?)", "dim"), width))
            continue
        parts.append(panel_text(name, hosts[name], width, max(0, count - shown), cols,
                                rows if name == carrier else None))
    if more_hosts:
        parts.append(Text(f"+{more_hosts} more hosts (widen the board, or G to pick fewer)", "dim")[:width])
    return Text("\n").join(parts)


class MetricsPanel(Static):
    """The board's CPU/GPU strip (id "metrics"): hidden until ``g``, then the chosen hosts' last samples, which the
    app puts there with :func:`hosts_text` — or one dim line saying nothing is reporting."""


class HostPicker(ModalScreen):
    """``G``: which hosts the CPU/GPU panel shows, several at once. One key each: a digit toggles that host on or
    off, Enter keeps the set, Escape or ``G`` closes it keeping what was already chosen — closing is never a way of
    losing ticks. Dismisses the chosen names, sorted; never None."""
    DEFAULT_CSS = """
    HostPicker { align: center bottom; background: $background 30%; }
    HostPicker > Static { width: 100%; height: auto; border: round $accent; padding: 0 1; background: $surface; }
    """

    def __init__(self, names: list[str], counts: dict[str, int], chosen: list[str]):
        super().__init__()
        self.names = list(names or [])                        # every host that reported, sorted
        self.counts = dict(counts or {})                      # host -> cards in its last sample
        self.picked: set[str] = {h for h in (chosen or []) if h in self.names}

    def body(self) -> Text:
        t = Text("show which hosts:  ", style="bold")
        if not self.names:
            return t.append("no host has reported CPU/GPU samples: set [collector] metrics_every = 2 on it", "dim")
        for n, name in enumerate(self.names, 1):
            cards = self.counts.get(name) or 0
            t.append(f"{n} [{'x' if name in self.picked else ' '}] {name}", "bold")
            t.append(f"  {cards} GPU{'s' if cards != 1 else ''}" if cards else "  no GPUs", "dim")
            t.append("   ")
        t.append("digit toggles · Enter, Esc or G closes", "dim")
        return t

    def compose(self) -> ComposeResult:
        yield Static(self.body())

    def on_key(self, ev) -> None:
        """Enter, Escape and G all close the picker keeping the set as it stands in it: closing is never a way of
        losing the ticks made in it. A digit toggles one host. Nothing else reaches the board's keys."""
        ev.stop(); ev.prevent_default()
        if ev.key in ("escape", "g", "enter"):
            self.dismiss(sorted(self.picked))
        elif ev.key.isdigit() and 1 <= int(ev.key) <= len(self.names):
            self.picked ^= {self.names[int(ev.key) - 1]}
            self.query_one(Static).update(self.body())


METRICS_NONE_MSG = "no host sends CPU/GPU samples: set [collector] metrics_every = 2 on the hosts to watch"
METRICS_HUB_MSG = "this hub has no CPU/GPU samples (it predates them)"


if __name__ == "__main__":
    preview_core_strip()
