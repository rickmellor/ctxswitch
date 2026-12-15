"""The board's NET row: the host's NIC, one line under the memory — its history and what it sends and receives now.

The samples here are the ones the panel's own tests use (``tests/test_metrics_board``'s ``_sample`` shape); a
collector that doesn't read the NIC sends no "net" key, and the panel is then byte for byte what it was before the
row existed."""
from __future__ import annotations

from test_metrics_board import _sample, _with_llm

from ctxswitch.client.tui.metrics_panel import hosts_text, line_count, panel_text

WIDTH = 62
SPARK = "▁▂▃▄▅▆▇█"


def entry(rx=1500.0, tx=125000.0, hist=None, llm=False, cards=0) -> dict:
    """One host's entry with a NIC: its latest rates and the hub's rx+tx history beside the cards'."""
    e = _sample(gpus=[] if not cards else _cards(cards))
    e["latest"]["net"] = {"rx_bps": rx, "tx_bps": tx, "ifaces": ["wlan0"]}       # in the sample, as the hub sends it
    e["history"]["net"] = [600.0, 900.0, 4000.0, 12000.0, 12000.0] if hist is None else hist
    return _with_llm(e) if llm else e


def _cards(n):
    return [{"index": i, "vendor": "amd", "name": "AMD GPU", "util": 5.0, "mem_used": 1e9, "mem_total": 2e9,
             "temp_c": 30.0, "power_w": 9.0} for i in range(n)]


def lines(e: dict, width=WIDTH) -> list[str]:
    return panel_text("gpu-host", e, width).plain.splitlines()


def test_the_net_row_sits_under_the_memory_and_above_the_llm_row_with_both_rates_on_it():
    ln = lines(entry(llm=True))
    assert ln[2].startswith("MEM") and ln[3].startswith("NET") and ln[4].startswith("LLM"), ln
    net = ln[3]
    assert "↓  1.5K/s" in net and "↑125.0K/s" in net          # bytes/s, 1 K = 1000 B, each a fixed 7 wide
    assert net.rstrip().endswith("125.0K/s")                    # and nothing after the two rates
    assert net[5] in SPARK and net.split("  ")[0] == "NET"        # the label is the CPU's and MEM's width, bold
    run = "".join(c for c in net if c in SPARK)                 # 12 000 B/s is this line's own peak: the run fits it
    assert run == "▁▂▃██", run
    # the row costs no line of its own: what a host counts is still its cards plus its LLM rows
    assert line_count(entry(llm=True)) == 3 and line_count(entry(cards=2)) == 2


def test_a_host_whose_collector_reads_no_nic_says_exactly_what_it_said_before():
    before, blind = lines(_sample()), lines(entry(rx=None, tx=None, hist=[]))
    assert not any(ln.startswith("NET") for ln in before)
    assert blind[3].rstrip().endswith("↓     —/s ↑     —/s") and blind[3].count("—") == 2, blind[3]
    assert blind[3].count("▁") == 9 and line_count(entry(rx=None, tx=None)) == line_count(_sample(gpus=[])) == 0
    # ... and with two cards in a panel one line too short for them, the NET row is still the one that stays
    # (the panel's room is height // 2 - 1 lines, and the NET row is one of them: it never runs past it)
    roomy = hosts_text({"gpu-host": entry(cards=2)}, ["gpu-host"], WIDTH, 15).plain.splitlines()
    assert sum(1 for ln in roomy if ln.startswith("#")) == 2 and any(ln.startswith("NET") for ln in roomy)
    assert len(roomy) <= 15 // 2 - 1, roomy
    tight = hosts_text({"gpu-host": entry(cards=2)}, ["gpu-host"], WIDTH, 13).plain.splitlines()
    assert len(tight) == 5 == 13 // 2 - 1 and any(ln.startswith("NET") for ln in tight), tight   # neither card fits
    assert any(ln.startswith("+2 more GPUs") for ln in tight), tight


def test_the_net_row_fits_every_pane_and_a_narrow_one_gives_up_its_history_first():
    e = entry(hist=[1000.0 * i for i in range(60)])
    for w in (41, 44, 52, 62, 100):
        ln = lines(e, w)
        assert all(len(x) <= w for x in ln), (w, ln)
        net = [x for x in ln if x.startswith("NET")]
        assert len(net) == 1 and "↓  1.5K/s" in net[0] and "↑125.0K/s" in net[0], (w, net)
    run = lambda w: len("".join(c for c in lines(e, w)[3] if c in SPARK))                    # noqa: E731
    assert run(41) < run(62) < run(100) == 12, (run(41), run(62), run(100))

def test_a_rate_and_its_dash_are_the_same_width_and_a_net_host_keeps_one_more_line():
    """The arrows never move: a number and the dash for a NIC that said nothing are both 8 wide. And the NET row is
    one of the lines a host always keeps — so a host with it costs one more fixed line than one without, and the
    height plan leaves one line less for its cards rather than running past the panel."""
    from ctxswitch.client.tui import metrics_panel as mp
    assert {len(mp._rate(v)) for v in (None, 0.0, 999.0, 1_234.0, 12_345_678.0, 9.9e9)} == {8}
    with_net, without = {"latest": {"net": {"rx_bps": 1.0, "tx_bps": 1.0}}}, {"latest": {}}
    assert (mp.fixed_lines(with_net), mp.fixed_lines(without)) == (4, 3)
    assert mp.plan_heights([10], 20, [4]) == ([4], 0) and mp.plan_heights([10], 20) == ([5], 0)   # 9 lines, less a "+N more"
