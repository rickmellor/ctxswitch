"""A quick reply says which question it answers: `a` on the board quotes the ask, so a bare "no" still reads.

The two text tests pin ``reply_body`` itself; the board test drives a real board (as the other board tests do: a
fake hub, tmux patched out, ``run_test``) from ``a`` to Enter and checks what reaches ``send_message``."""
from __future__ import annotations

from textual.widgets import Input

from ctxswitch.client import fmt
from ctxswitch.client.tui import app as tui
from tests.test_control import S, _board, _rows, _wait


def test_reply_body_quotes_the_ask_on_one_line_then_the_typed_text():
    body = tui.reply_body("Ship it?", "no")
    assert body == 'Re your question "Ship it?":\n\nno'
    head, _, typed = body.partition("\n\n")
    assert head.startswith('Re your question "') and head.endswith('":')
    assert "\n" not in head and typed == "no"


def test_a_long_multi_line_ask_is_cut_to_one_line():
    ask = "Which of the three options " * 10 + "\n\nsecond paragraph\n  indented"
    quoted = fmt.one_line(ask, 120)
    assert "\n" not in quoted and len(quoted) <= 120
    head, _, typed = tui.reply_body(ask, "yes").partition("\n\n")
    assert head == f'Re your question "{quoted}":'


async def test_a_board_reply_sends_the_quoted_body_to_the_asks_own_ref(monkeypatch, tmp_path):
    ask = {"ref": "3:plain", "kind": "plain", "text": "Ship it?", "answered": False}
    rows = _rows(1)
    rows[0]["open_asks"] = [dict(ask)]
    rows[0]["asks"] = [dict(ask)]
    app = _board(monkeypatch, tmp_path, rows)
    sent: list = []
    monkeypatch.setattr(tui.CtxApp, "send_message", lambda self, key, text, ask=None: sent.append((key, text, ask)))
    async with app.run_test(size=(70, 30)) as pilot:
        await pilot.pause(1)
        assert app._selected_session() is not None and app._selected_session()["key"] == S[0]
        app.action_reply()
        await pilot.pause(0.2)
        assert app.input_mode == "reply"
        assert app.pending_reply == (S[0], "3:plain", "Ship it?")          # the ask's text travels with it
        app.query_one("#filter").value = "no"
        app.on_input_submitted(tui.Input.Submitted(app.query_one("#filter"), "no"))
        await _wait(pilot, "the reply to reach send_message", lambda: len(sent) == 1)
        key, body, ref = sent[0]
        assert key == S[0] and ref == "3:plain"
        assert body.startswith('Re your question "') and 'Re your question "Ship it?":' in body
        assert body.endswith("\n\nno") and app.pending_reply is None