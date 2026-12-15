"""The N4 Pro's touch strip as the board's CPU/GPU view: what each zone says, and nothing else.

The strip is four zones of 176×112, and each is one `DockFace` — a large line drawn big and up to three small ones —
which is about twenty characters of text at a time. So the hub's `GET /v1/metrics` body (`HubClient.metrics()`, whose
"hosts" maps a name to `{"latest": {...}, "age_s": n, "history": {...}}`) is laid out as *pages*: page 0 is the
summary, one zone per shown host, and every host after that has a page of its own — CPU, MEM, GPU and either the LLM
or the VRAM it adds up to.

This is the page layout only: no Pillow, no device, no board, no network — `pages` and `zones` take the body and the
picked names and answer faces, so it is a test of strings. The board's own panel (`tui/metrics_panel.py`) is the wide
version of the same data; here every field is read the same defensive way it reads them there, a missing or
non-number value being "—" rather than a guess, and nothing is ever wider than a zone.
"""
from __future__ import annotations

from ctxswitch.client.dock import DockFace, _title

GB = 1 << 30                                 # GiB, as btop and nvidia-smi count RAM and VRAM
ZONES = 4                                    # the strip's four zones: every page is four faces, always
SHOWN = 4                                    # …and a summary names at most four hosts, one a zone
STALE_S = 10                                 # a host older than this on the hub is dimmed
MAX_CHARS = 20                               # a line of text on a zone, the ellipsis cutting it to fit
PER_LINE = 2                                 # the GPU zone reads two cards to a line: "#0 85% #1 90%"
CARD_LINES = 3                               # …over at most three of them
MORE_ABOVE = 6                               # past six cards there is no room for the rest: "+N more" says how many
DASH = "—"


# ------------------------------------------------------------------------------------------------ the numbers


def _f(v) -> float | None:
    """The number when there is one, else None — so a missing field prints its dash and a zero its 0."""
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _pct(v) -> str:
    """A percentage as a whole number, and a dash when the collector had no answer."""
    f = _f(v)
    return DASH if f is None else f"{round(f)}%"


def _rate(bps) -> str:
    """Bytes per second as short as a zone can hold — "1.2M/s", "940B/s" — 1 K = 1000 B, as a NIC counts, not GiB,
    and no padding: a NIC that reported nothing is a dash, so the arrows beside it never move."""
    v = _f(bps)
    if v is None:
        return DASH + "/s"
    for div, letter in ((1000 ** 3, "G"), (1000 ** 2, "M"), (1000, "K")):
        if abs(v) >= div:
            return f"{v / div:.1f}{letter}/s"
    return f"{v:.0f}B/s"


def _gib(b) -> float | None:
    v = _f(b)
    return None if v is None else v / GB


def _gib_text(b) -> str:
    """A byte count as gigabytes, whole: "31G", and a dash when the collector had no answer."""
    g = _gib(b)
    return DASH if g is None else f"{g:.0f}G"


def _fit(text, width: int = MAX_CHARS) -> str:
    """A line that is never wider than a zone: whitespace folded as `_title` folds it, and an ellipsis where `_title`
    would cut — `_title` for the ten it is written for, the zone's whole width for the rest."""
    s = " ".join(str(text or "").split())
    if len(s) <= width:
        return s
    if width >= 4 and width <= 10:
        return _title(s)
    return s[:max(1, width - 1)] + "…"


# --------------------------------------------------------------------------------------------------- the fields


def _hosts(body: dict | None) -> dict:
    hosts = (body or {}).get("hosts")
    return hosts if isinstance(hosts, dict) else {}


def _shown(body: dict | None, picked: list[str]) -> list[str]:
    """The hosts the strip shows, in sorted order: the picked ones the hub has a sample from, or — when nothing is
    picked, as the board's own `G` picker starts out — every host in the body."""
    hosts = _hosts(body)
    names = [h for h in (picked or []) if h in hosts]
    return sorted(names if names else hosts)


def _latest(entry) -> dict:
    latest = (entry or {}).get("latest")
    return latest if isinstance(latest, dict) else {}


def _cards(entry) -> list[dict]:
    return [g for g in (_latest(entry).get("gpus") or []) if isinstance(g, dict)]


def _card(g: dict, i: int) -> int:
    """A card's number: the index the collector sent when it is one, else its place in the list."""
    idx = g.get("index")
    return i if not isinstance(idx, int) or isinstance(idx, bool) else idx


def _llm(entry) -> dict:
    llm = _latest(entry).get("llm")
    return llm if isinstance(llm, dict) else {}


def _is_llm(entry) -> bool:
    """Whether this host runs the LLM seats: the sample carries an "llm" block at all, as one that scrapes seats
    sends it and one that doesn't sends no such key."""
    return bool(_llm(entry))


def _cpu_pct(entry) -> float | None:
    return _f((_latest(entry).get("cpu") or {}).get("pct"))


def _mem_pct(entry) -> float | None:
    """Memory as a percentage of what the box has, from the used and total the collector sent."""
    mem = _latest(entry).get("mem") or {}
    used, total = _f(mem.get("used")), _f(mem.get("total"))
    if used is None or not total:
        return None
    return used / total * 100


def _gpu_avg(entry) -> float | None:
    """The rig's average card load, over the cards that said one; None when no card did."""
    vals = [_f(g.get("util")) for g in _cards(entry)]
    vals = [v for v in vals if v is not None]
    return sum(vals) / len(vals) if vals else None


def _stale(entry) -> bool:
    """Whether the hub hasn't heard from this host in STALE_S: it still shows, dimmed."""
    age = _f((entry or {}).get("age_s"))
    return age is not None and age > STALE_S


def _tok_s(entry) -> float | None:
    return _f((_llm(entry).get("total") or {}).get("tok_s"))


def _duty(entry) -> float | None:
    return _f((_llm(entry).get("total") or {}).get("duty"))


def _net(entry) -> dict:
    net = _latest(entry).get("net")
    return net if isinstance(net, dict) else {}


# ------------------------------------------------------------------------------------------------------- pages


def pages(body: dict | None, picked: list[str]) -> list[str | None]:
    """The strip's pages: the summary — ``None``, the page that names no one — then one page per shown host, in sorted
    order. ``picked`` are the hosts the board chose to show; the ones the hub has no sample from are skipped, and an
    empty ``picked`` shows every host the body has. No body is the one summary page, which then says "no metrics"."""
    return [None] + _shown(body, picked)


def zones(body: dict | None, picked: list[str], page: int) -> list[DockFace]:
    """One page of the strip as its four zones, always four faces: `page` taken modulo `pages`, so the knob turning
    past the last host comes back to the summary, and a page the body can't answer is blanks."""
    ps = pages(body, picked)
    p = ps[int(page) % len(ps)]
    if p is None:
        return _summary(body, picked)
    return _host_page(body, picked, p)


# --------------------------------------------------------------------------------------------- the summary page


def _summary(body: dict | None, picked: list[str]) -> list[DockFace]:
    """The summary: one zone a shown host — its name, its load, its cards, its traffic — and the rest of the strip
    blank. A host the hub hasn't heard from in STALE_S wears the dim, as the board dims a stale one."""
    hosts = _hosts(body)
    shown = _shown(body, picked)
    if not shown:
        return [DockFace(lines=("no metrics",), dim=True)] + [DockFace()] * (ZONES - 1)
    faces = [_host_face(h, hosts[h]) for h in shown[:SHOWN]]
    return faces + [DockFace()] * (ZONES - len(faces))


def _host_face(host: str, entry) -> DockFace:
    """One zone of the summary: the host's name over its CPU and memory, its cards or its LLM, and its NIC."""
    llm = _tok_s(entry)
    avg, n = _gpu_avg(entry), len(_cards(entry))
    if n:
        second = f"GPU {_pct(avg)} ×{n}"
    else:
        second = "no GPU"
    if llm is not None:
        second = f"GPU {round(avg) if avg is not None else DASH}% LLM {DASH if llm is None else f'{llm:.0f}'} t/s"
    net = _net(entry)
    return DockFace(lines=(_fit(host),),
                    small=(f"CPU {_pct(_cpu_pct(entry))} MEM {_pct(_mem_pct(entry))}", _fit(second),
                           f"↓{_rate(net.get('rx_bps'))} ↑{_rate(net.get('tx_bps'))}"),
                    dim=_stale(entry))


# ------------------------------------------------------------------------------------------------- a host page


def _host_page(body: dict | None, picked: list[str], host: str) -> list[DockFace]:
    """One host's page: the CPU, the memory, the cards, and then either the LLM seats or the VRAM they add up to."""
    entry = (_hosts(body) or {}).get(host) or {}
    mem = _latest(entry).get("mem") or {}
    net = _net(entry)
    dim = _stale(entry)
    cpu = DockFace(lines=(_fit(host),), small=(f"CPU {_pct(_cpu_pct(entry))}", _temp(entry)), dim=dim)
    mem_face = DockFace(lines=("MEM",),
                        small=(f"{_gib_text(mem.get('used'))}/{_gib_text(mem.get('total'))} "
                               f"{_pct(_mem_pct(entry))}",
                               f"↓{_rate(net.get('rx_bps'))}", f"↑{_rate(net.get('tx_bps'))}"), dim=dim)
    return [cpu, mem_face, _gpu_face(entry, dim), _last_face(entry, dim)]


def _temp(entry) -> str:
    """The CPU's temperature, whole degrees — a collector that reads no sensor says a dash."""
    t = _f((_latest(entry).get("cpu") or {}).get("temp_c"))
    return DASH if t is None else f"{t:.0f}°C"


def _gpu_face(entry, dim: bool) -> DockFace:
    """The cards: their number and load, two to a line over three lines, "+N more" as the third when there are more
    than six — and "none" for a host with no cards, which is most of the machines on the rig."""
    cards = _cards(entry)
    if not cards:
        return DockFace(lines=("GPU",), small=("none",), dim=dim)
    pairs = [f"#{_card(g, i)} {_pct(g.get('util'))}" for i, g in enumerate(cards)]
    small = [_fit(" ".join(pairs[i:i + PER_LINE])) for i in range(0, len(pairs), PER_LINE)][:CARD_LINES]
    if len(cards) > MORE_ABOVE:                                # more than six cards: the last line counts the rest
        small[-1] = f"+{len(cards) - (CARD_LINES - 1) * PER_LINE} more"
    return DockFace(lines=("GPU",), small=tuple(small), dim=dim)


def _last_face(entry, dim: bool) -> DockFace:
    """The strip's last zone: an LLM host's seats — their rate now and how busy they are — or, for every other host,
    the VRAM and the power the cards add up to."""
    if _is_llm(entry):
        tok, duty = _tok_s(entry), _duty(entry)
        return DockFace(lines=("LLM",),
                        small=(f"{DASH if tok is None else f'{tok:.0f}'} tok/s", f"duty {_pct(duty)}"), dim=dim)
    # the cards' memory is counted in GiB, their power in watts: a total per field, and a unit once per line
    used, total = _gib(_total(_col(entry, "mem_used"))), _gib(_total(_col(entry, "mem_total")))
    watts = _total(_col(entry, "power_w"))
    return DockFace(lines=("VRAM",), small=(f"{_n(used)}/{_n(total)}G", f"{_n(watts)}W"), dim=dim)


def _col(entry, key: str) -> list:
    """One field of every card: the numbers only, so a card that named none — a vendor that reports no power — drops
    out of the total rather than reading as a zero in it."""
    return [v for v in (_f(g.get(key)) for g in _cards(entry)) if v is not None]


def _total(vals: list) -> float | None:
    """The total over those numbers, None when there were none: a total with no addend is not zero, it is nothing
    known, and the VRAM zone says a dash."""
    return sum(vals) if vals else None


def _n(v) -> str:
    """A whole number, or a dash when nothing reported one — so each half of "230/256G" can be a dash on its own."""
    f = _f(v)
    return DASH if f is None else f"{f:.0f}"


def _sum(vals: list) -> float | None:
    """The total over the cards that reported one, None when the whole fleet is silent — a sum with no addend is not
    zero, it is nothing known."""
    have = [v for v in vals if v is not None]
    return sum(have) if have else None