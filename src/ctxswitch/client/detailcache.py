"""A short memo of session detail bodies, so a board selection answers from memory when the hub just spoke.

``HubClient.session`` costs a round trip (0.1-6 s on a loaded hub) and the board asks it again for the same
``(key, turns)`` the moment a row is re-selected or a list poll re-renders the card. This holds the last body per
``(key, turns)`` for a TTL and says how old it is; nothing here decides staleness for the caller, it only records when
a fetch landed. The board fetches details from Textual worker threads, so every method takes one lock; bodies are
handed back as the hub gave them (the hub's JSON, re-parsed per response), and the TTL counts monotonic time, which
never goes backwards across a suspend.
"""
from __future__ import annotations

import threading
import time

Entry = tuple[float, object]        # (fetched_at, body), as the clock's units


class DetailCache:
    """{(key, turns): (fetched_at, body)} with a TTL in seconds.

    ``clock`` defaults to ``time.monotonic``; tests (and anything that wants to age the entries without waiting) pass
    one that counts however they like. ``ttl <= 0`` makes every entry stale at once.
    """

    def __init__(self, ttl: float = 15.0, clock=time.monotonic):
        self.ttl = float(ttl)
        self.clock = clock
        self._entries: dict[tuple[str, int], Entry] = {}
        self._lock = threading.Lock()

    def get(self, key: str, turns: int = 50) -> object | None:
        """The body for ``(key, turns)``, or None when there is none — whatever its age. A body may itself be None (an
        older hub answering "no such session"); that entry still counts as one, which ``age`` and ``fresh`` show."""
        with self._lock:
            hit = self._entries.get((key, turns))
        return hit[1] if hit else None

    def fresh(self, key: str, turns: int = 50) -> bool:
        """Whether ``(key, turns)`` was fetched inside the TTL. An entry that has aged out still answers ``get``."""
        age = self.age(key, turns)
        return age is not None and age < self.ttl

    def put(self, key: str, turns: int = 50, body: object | None = None) -> None:
        """Remember a body as fetched now. Only callers that got a reply should say so: a failed fetch keeps the old
        entry, so a hub that goes away leaves what it said last readable for the rest of the TTL."""
        with self._lock:
            self._entries[(key, turns)] = (self.clock(), body)

    def age(self, key: str, turns: int = 50) -> float | None:
        """How long ago ``(key, turns)`` was fetched, in the clock's units; None when there is no entry."""
        with self._lock:
            hit = self._entries.get((key, turns))
        return (self.clock() - hit[0]) if hit else None

    def drop(self, key: str, turns: int | None = None) -> bool:
        """Forget one ``(key, turns)``, or every entry for ``key`` when ``turns`` is None. True when something went."""
        with self._lock:
            if turns is None:
                doomed = [k for k in self._entries if k[0] == key]
                for k in doomed:
                    del self._entries[k]
                return bool(doomed)
            return self._entries.pop((key, turns), None) is not None

    def clear(self) -> None:
        """Forget everything: a client that starts over (a hub that changed address) should not answer from the old
        one's bodies."""
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)