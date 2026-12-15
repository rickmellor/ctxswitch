"""The N4 Pro's strip as the board's CPU/GPU view: which pages there are, and what each zone of a page says.

Pure layout — `pages` and `zones` are handed the hub's `GET /v1/metrics` body and answer `DockFace`s, so there is no
device, no board and no drawing here: a face is read as `lines` and `small`, and the shapes below are the ones
`tests/test_metrics_board.py`'s `_sample` sends. Hosts are named devbox and gpu-host, as on any public machine."""
from __future__ import annotations

import pytest

from ctxswitch.client.dock import describe
from ctxswitch.client.dock_metrics import pages, zones

pytestmark = pytest.mark.timeout(10)

GB = 1 << 30                                  # GiB, as the collector counts memory and VRAM


def card(i: int, util: float, used: float = 28.8, total: float = 32.0, power: float = 21.0) -> dict:
    """One GPU as the sample lists it: its index, its load, and the VRAM and power the VRAM zone adds up."""
    return {"index": i, "util": util, "mem_used": used * GB, "mem_total": total * GB, "power_w": power}


BODY = {"hosts": {
    "gpu-host": {"age_s": 3.0, "history": {}, "latest": {
        "cpu": {"pct": 37.4, "temp_c": 46.4},
        "mem": {"used": 41 * GB, "total": 62 * GB},
        "gpus": [card(0, 85.0), card(1, 90.0)],
        "net": {"rx_bps": 1500.0, "tx_bps": 125000.0},
        "llm": {"total": {"tok_s": 306.4, "duty": 31.7}}}},
    "devbox": {"age_s": 42.0, "history": {}, "latest": {
        "cpu": {"pct": 4.0},
        "mem": {"used": 8 * GB, "total": 16 * GB},
        "gpus": []}}}}


def say(faces) -> list[str]:
    """Four zones in words, as `ctx dock --no-device` prints them."""
    return [describe(f) for f in faces]


NO_CARDS = {"hosts": {"devbox": {"age_s": 1.0, "latest": {"cpu": {"pct": 1.0},
                                                         "gpus": [card(0, 80.0), card(1, 96.0)]}}}}


def test_pages_are_the_summary_then_one_a_shown_host_and_a_picked_host_the_hub_never_heard_from_is_skipped():
    assert pages(BODY, []) == [None, "devbox", "gpu-host"]           # nothing picked: every host, sorted
    assert pages(BODY, ["gpu-host"]) == [None, "gpu-host"]           # the board's G picker, one host
    assert pages(BODY, ["gpu-host", "devbox"]) == [None, "devbox", "gpu-host"]     # …sorted, not as picked
    assert pages(BODY, ["gpu-host", "gone-box"]) == [None, "gpu-host"]   # a host with no sample: no page at all
    assert pages(BODY, ["gone-box"]) == [None, "devbox", "gpu-host"]  # nothing left picked: every host again
    assert pages(None, []) == [None] and pages({}, []) == [None]     # no body is the one summary page
    assert pages(BODY, [])[0] is None                                # the summary is the page that names no one


def test_the_summary_puts_one_host_a_zone_left_to_right_with_the_load_the_cards_and_the_nic():
    faces = zones(BODY, [], 0)
    assert len(faces) == 4
    assert say(faces) == [
        "'devbox' small='CPU 4% MEM 50% | no GPU | ↓—/s ↑—/s' dim",      # 42 s old on the hub, so dimmed
        "'gpu-host' small='CPU 37% MEM 66% | GPU 88% LLM 306 t/s | ↓1.5K/s ↑125.0K/s'",
        "''",
        "''"]
    assert zones(BODY, ["gpu-host"], 0)[0].lines == ("gpu-host",)       # one host picked: one zone, three blank
    assert say(zones(BODY, ["gpu-host"], 0))[1:] == ["''", "''", "''"]
    assert say(zones(None, [], 0)) == ["'no metrics' dim", "''", "''", "''"]     # and no body says so
    # the average of 85 and 90 is 88, and this host reports no memory: a dash, never a guess
    assert say(zones(NO_CARDS, [], 0)) == \
        ["'devbox' small='CPU 1% MEM — | GPU 88% ×2 | ↓—/s ↑—/s'", "''", "''", "''"]


def test_a_host_page_is_its_cpu_its_memory_its_cards_and_the_llm_or_the_vram_they_add_up_to():
    gpu_host = say(zones(BODY, [], 2))
    assert gpu_host == ["'gpu-host' small='CPU 37% | 46°C'",
                        "'MEM' small='41G/62G 66% | ↓1.5K/s | ↑125.0K/s'",
                        "'GPU' small='#0 85% #1 90%'",
                        "'LLM' small='306 tok/s | duty 32%'"]
    devbox = say(zones(BODY, [], 1))
    assert devbox == ["'devbox' small='CPU 4% | —' dim",              # stale all the way down the page
                      "'MEM' small='8G/16G 50% | ↓—/s | ↑—/s' dim",
                      "'GPU' small='none' dim",
                      "'VRAM' small='—/—G | —W' dim"]                  # no cards: nothing to add up, and a dash
    assert say(zones(BODY, [], 4)) == devbox                          # three pages: 4 wraps to page 1, devbox
    assert say(zones(BODY, [], 99)) == say(zones(BODY, [], 0))         # …and 99 wraps past them to the summary
    assert len(zones(BODY, [], 99)) == 4                               # …every page is four zones anyway

    # eight cards: two to a line over three, the last counting the ones that didn't fit, and the VRAM they sum to
    eight = {"hosts": {"gpu-host": {"age_s": 1.0, "latest": {
        "cpu": {"pct": 9.0, "temp_c": 51.0}, "mem": {"used": GB, "total": 2 * GB},
        "gpus": [card(i, i * 10.0) for i in range(8)]}}}}
    assert say(zones(eight, [], 1)) == [
        "'gpu-host' small='CPU 9% | 51°C'",
        "'MEM' small='1G/2G 50% | ↓—/s | ↑—/s'",
        "'GPU' small='#0 0% #1 10% | #2 20% #3 30% | +4 more'",
        "'VRAM' small='230/256G | 168W'"]                              # 8 × 28.8 GiB and 8 × 32 GiB, and 8 × 21 W