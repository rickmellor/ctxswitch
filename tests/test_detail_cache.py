"""The session-detail memo in front of ``HubClient.session``: what it answers from memory, what it still asks the hub
for, and what happens when the hub does not answer.

Every case drives a real ``HubClient`` whose httpx client is pointed at an ``httpx.MockTransport``, so the thing under
test is the request path itself — the URL, the ``turns`` parameter, the status handling — and not a stand-in for it.
The injection is the least invasive one the code already uses elsewhere (tests/test_mcp.py, tests/test_wrapup.py swap
``client._c`` for a TestClient): the transport is set on the real client, so no production code changes and no call
site learns about it. ``clock`` is passed into the constructor, so ageing an entry is a number, not a sleep."""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from ctxswitch.client.hubclient import HubClient
from ctxswitch.common.config import Config

KEY = "laptop/claude/s1"


class Clock:
    """A monotonic clock the test moves by hand: no sleeping, and no wall clock to race."""

    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _client(handler, clock: Clock | None = None, ttl: float = 15.0) -> HubClient:
    cfg = Config()
    cfg.hub.token = "t"
    c = HubClient(cfg, detail_ttl=ttl, clock=clock or Clock())
    c._c = httpx.Client(base_url="http://hub.test", headers=c.headers, timeout=5,
                        transport=httpx.MockTransport(handler))
    return c


def _counting(body: dict | None = None, status: int = 200):
    """A handler that answers ``body`` and counts what it was asked, with the query string it was given."""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(status, json=body or {"key": KEY, "turns": []})

    return handler, calls


def test_a_second_ask_within_the_ttl_is_answered_from_memory():
    clock = Clock()
    handler, calls = _counting({"key": KEY, "turns": [{"idx": 0}]})
    c = _client(handler, clock)
    first = c.session(KEY, turns=8)
    clock.advance(14.9)                       # still inside the 15 s TTL
    second = c.session(KEY, turns=8)
    assert len(calls) == 1
    assert second == first and c.cached_session(KEY, turns=8) == first
    assert c.details.fresh(KEY, 8) and c.details.age(KEY, 8) == pytest.approx(14.9)


def test_once_the_ttl_passes_the_body_is_asked_for_again():
    clock = Clock()
    handler, calls = _counting()
    c = _client(handler, clock)
    c.session(KEY, turns=8)
    clock.advance(15.0)
    assert not c.details.fresh(KEY, 8)
    assert c.details.age(KEY, 8) == pytest.approx(15.0)
    c.session(KEY, turns=8)
    assert len(calls) == 2
    assert calls[1].url.path == f"/v1/sessions/{KEY}" and calls[1].url.params["turns"] == "8"


def test_fresh_always_goes_to_the_hub():
    clock = Clock()
    handler, calls = _counting({"key": KEY, "turns": [1, 2, 3]})
    c = _client(handler, clock)
    c.session(KEY, turns=8)
    c.session(KEY, turns=8, fresh=True)
    c.session(KEY, turns=8, fresh=True)
    assert len(calls) == 3
    assert c.details.age(KEY, 8) == 0.0         # the last fetch is the one on record


def test_a_failed_fetch_leaves_the_cached_body_and_raises():
    clock = Clock()
    state = {"fail": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if state["fail"]:
            raise httpx.ConnectError("hub unreachable", request=request)
        return httpx.Response(200, json={"key": KEY, "turns": [{"idx": 9}]})

    c = _client(handler, clock)
    good = c.session(KEY, turns=8)
    clock.advance(10.0)                          # inside the TTL, so the memo still answers
    state["fail"] = True
    with pytest.raises(httpx.ConnectError):
        c.session(KEY, turns=8, fresh=True)      # ... but a forced fetch cannot be had
    assert c.details.age(KEY, 8) == pytest.approx(10.0) and c.details.fresh(KEY, 8)
    assert c.cached_session(KEY, 8) == good      # the body the hub gave is still what memory holds
    state["fail"] = False
    c.session(KEY, turns=8, fresh=True)          # and the hub answers again, replacing it
    assert c.details.age(KEY, 8) == 0.0


def test_cached_session_never_requests():
    handler, calls = _counting({"key": KEY, "turns": [1]})
    c = _client(handler)
    assert c.cached_session(KEY, 8) is None
    assert not calls
    c.session(KEY, turns=8)
    assert c.cached_session(KEY, 8) == {"key": KEY, "turns": [1]}
    assert c.cached_session(KEY, 0) is None and c.cached_session("laptop/claude/other", 8) is None
    assert len(calls) == 1


def test_turns_are_separate_entries():
    handler, calls = _counting({"key": KEY, "turns": []})
    c = _client(handler)
    c.session(KEY, turns=8)
    c.session(KEY, turns=0)
    assert len(calls) == 2 and {r.url.params["turns"] for r in calls} == {"8", "0"}
    c.session(KEY, turns=8)
    assert len(calls) == 2                        # (key, 8) is still inside its TTL
    c.session(KEY, turns=0)
    assert len(calls) == 2
    assert c.cached_session(KEY, 8) is not c.cached_session(KEY, 0)
    assert len(c.details) == 2


def test_a_session_the_hub_does_not_have_is_remembered_too():
    handler, calls = _counting(status=404)
    c = _client(handler)
    assert c.session("laptop/claude/gone", turns=8) is None
    assert c.session("laptop/claude/gone", turns=8) is None
    assert len(calls) == 1
    assert c.details.fresh("laptop/claude/gone", 8) and c.cached_session("laptop/claude/gone", 8) is None


def test_get_put_from_four_threads_keeps_one_body_per_key():
    clock = Clock()
    barrier = threading.Barrier(4)

    def handler(request: httpx.Request) -> httpx.Response:
        key = request.url.path.removeprefix("/v1/sessions/")
        return httpx.Response(200, json={"key": key, "turns": []})

    c = _client(handler, clock)

    def fetch(i: int) -> None:
        key = f"laptop/claude/s{i}"
        barrier.wait()                            # all four threads ask at once, as the board's workers do
        for _ in range(25):
            body = c.session(key, turns=8)
            assert body["key"] == key
            assert c.cached_session(key, 8) == body
            assert c.details.fresh(key, 8)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(fetch, range(1, 5)))
    assert len(c.details) == 4
    assert all(c.cached_session(f"laptop/claude/s{i}", 8)["key"] == f"laptop/claude/s{i}" for i in range(1, 5))


def test_age_and_fresh_agree_for_an_entry_never_fetched():
    c = _client(*_counting())
    assert c.details.get(KEY, 8) is None and c.details.age(KEY, 8) is None and not c.details.fresh(KEY, 8)


def test_a_zero_ttl_never_answers_from_memory():
    clock = Clock()
    handler, calls = _counting()
    c = _client(handler, clock, ttl=0)
    c.session(KEY, turns=8)
    clock.advance(0.001)
    c.session(KEY, turns=8)
    assert len(calls) == 2