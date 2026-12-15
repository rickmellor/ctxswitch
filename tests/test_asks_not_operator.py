"""A plain question is answered by the operator's next prompt, never by a ctxswitch delivery: a peer session's
message (AGENT_HEAD) or a tool's (TOOL_HEAD) is also a user entry, and it must leave the ask open."""
from claude_rows import assistant, system, text, user
from conftest import feed_all

from ctxswitch.collector.adapters.claude import ClaudeParser
from ctxswitch.common.inject import AGENT_HEAD, TOOL_HEAD, not_operator


def _ask_then(entry):
    """Feed: prompt, an assistant plain question, the turn closing, then ``entry``; return the closed turn."""
    rows = [
        user("do X", "2026-10-28T10:00:00Z"),
        assistant([text("Done with X.\nShall I also do Y?")], "2026-10-28T10:00:05Z"),
        system("turn_duration", "2026-10-28T10:00:06Z"),
    ]
    p = feed_all(ClaudeParser(), rows)
    assert p.current.complete and p.current.asks == []      # plain asks are added at close, not before
    p.feed(entry, "2026-10-28T10:10:00Z")
    t0 = p.drain()[0]
    assert len(t0.asks) == 1 and t0.asks[0].kind == "plain" and t0.asks[0].text == "Shall I also do Y?"
    return p, t0


def test_not_operator_recognises_both_heads():
    assert not_operator(f"{AGENT_HEAD} from devbox/other:\n\nplease fix this")
    assert not_operator(f"  {TOOL_HEAD}\n\nhere is the payload")
    assert not not_operator("yes, do Y")
    assert not not_operator(f"note: {AGENT_HEAD.lower()} wrote to me")   # a prefix match, lower or after prose


def test_peer_message_does_not_answer_the_plain_ask():
    p, t0 = _ask_then(user(f"{AGENT_HEAD} from devbox/other session:\n\nplease also run the tests",
                           "2026-10-28T10:10:00Z"))
    ask = t0.asks[0]
    assert not ask.answered and ask.answer is None and ask.answered_at is None
    # the delivery still closed the turn and opened its own
    assert t0.complete and p.current is not None and p.current.user_text.startswith(AGENT_HEAD)


def test_tool_message_does_not_answer_the_plain_ask():
    p, t0 = _ask_then(user(f"{TOOL_HEAD}\n\nthe scheduled report is ready", "2026-10-28T10:10:00Z"))
    ask = t0.asks[0]
    assert not ask.answered and ask.answer is None and ask.answered_at is None
    assert t0.complete and p.current is not None and p.current.user_text.startswith(TOOL_HEAD)


def test_typed_prompt_still_answers_the_plain_ask():
    p, t0 = _ask_then(user("yes, do Y", "2026-10-28T10:10:00Z"))
    ask = t0.asks[0]
    assert ask.answered and ask.answer == "yes, do Y" and ask.answered_at == "2026-10-28T10:10:00Z"