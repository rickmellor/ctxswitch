"""Claude Code transcript parser (~/.claude/projects/<cwd-slug>/<sessionId>.jsonl).

Entry types that matter (surveyed across 2.1.128–2.1.312 files, see DESIGN.md):
  user        human prompt (content: str | [{type:text}]) or tool results (content: [{type:tool_result}]);
              isMeta + origin.kind=peer = message from another session; isSidechain = subagent traffic (skipped);
              isCompactSummary = compaction summary injected as a user entry.
  assistant   content blocks text / tool_use; message.model, message.usage (tokens per request, summed onto the turn).
  system      subtype turn_duration (the harness closed the turn), compact_boundary, api_error, away_summary,
              local_command, scheduled_task_fire.
  ai-title / custom-title / agent-name / permission-mode   session metadata.
  attachment  two kinds say anything. hook_success on SessionStart: what saint-pool --hook told the session about the
              local Qwen pool (meta pool / pool_at / pool_how). queued_command: what landed while the turn was running
              — a message to a busy session, a background task's notification, an operator's follow-up — whose text is
              the harness's own ``prompt`` field (its ``origin.body`` is the same message bare, with the header and any
              routing prefix cut off) and goes onto the turn as mid_texts.
  everything else (attachment of other kinds, atis-latch, last-prompt, mode, pr-link, queue-operation,
  file-history-*, cost-state, api-request*, tools-used)   ignored.

One API reply is also the host's cloud throughput: the same lines say when the request was triggered, when its last
block arrived, and how many tokens it produced, so ``drain_calls`` reports them as call records (end/dur_s/out/model,
without the agent label — only the indexer knows which profile ran the session).
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from ctxswitch.common import inject
from ctxswitch.common.schema import PLAN_ASK, USAGE_KEYS, Ask, ToolTally, Turn, add_usage, question_text, trim

EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
READ_TOOLS = {"Read", "Grep", "Glob", "LS", "WebFetch", "WebSearch", "ToolSearch"}
AGENT_TOOLS = {"Agent", "Task", "Workflow"}
PLAN_REJECTED = "The user doesn't want to proceed with this tool use."
_REJECT_FEEDBACK = re.compile(r"the user said:\s*(.*)\Z", re.S)
_CMD = re.compile(r"<command-name>(/[^<\s]+)</command-name>")

# The local Qwen pool (saint-pool): the one thing in the transcript that says what this session was told about it.
# Only the hook_success line counts, not the hook_additional_context attachment Claude also writes: same text, twice.
_POOL_HOOK = (("unreachable", re.compile(r"LOCAL POOL ON but", re.I)),
              ("on", re.compile(r"LOCAL POOL ON \(", re.I)))
# `saint-pool on|off|status` run inside the session, whole lines only: a grep hit that quotes the script's own
# `echo "saint-pool: ON ($URL, reachable)"` carries a line number and indentation, so it can't match.
# Unreachable first: "UNREACHABLE" ends in "reachable", so the plain-ON pattern would otherwise claim it.
_POOL_CMD = (("unreachable", re.compile(r"^saint-pool: ON \(.*(UNREACHABLE|not reachable).*$", re.M | re.I)),
             ("on", re.compile(r"^saint-pool: ON \(.*reachable\)$", re.M | re.I)),
             ("off", re.compile(r"^saint-pool: OFF$", re.M | re.I)))


_USAGE_MAP = (("input", "input_tokens"), ("output", "output_tokens"), ("cache_read", "cache_read_input_tokens"),
              ("cache_creation", "cache_creation_input_tokens"))


COUNTED_KEEP = 64                    # a reply's lines never straddle more replies than this
MID_TEXT_CHARS = 800                 # a mid-turn arrival keeps its head (a message match needs its first 200 chars)
MID_KEEP = 32                        # ... and a turn keeps this many of its most recent ones: the open turn is
                                     # re-emitted as the file grows, so an arrival is matched within a poll of landing;
                                     # the cap is for a collector coming back to a long turn's queue


def _epoch(ts: Any) -> float | None:
    """An entry's ISO instant as epoch seconds, None when it isn't one."""
    if not isinstance(ts, str):
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _result_text(r: dict) -> str:
    """A tool_result's text: harnesses give it as a plain string or as a list of blocks."""
    t = r.get("content")
    if isinstance(t, list):
        return "\n".join(c.get("text", "") for c in t if isinstance(c, dict))
    return t if isinstance(t, str) else ""


def pool_catch_up(data: bytes) -> dict[str, str]:
    """The pool state an already-read transcript holds (``pool``/``pool_at``/``pool_how``, {} when none): for a saved
    parser state from before the pool was tracked, read once. Only lines that mention saint-pool are parsed."""
    from ctxswitch.collector.indexer import parse_json_line
    p = ClaudeParser()
    for line in data.split(b"\n"):
        if b"saint-pool" in line:
            e = parse_json_line(line)
            if e is not None:
                p.feed(e, 0)
    return {k: p.meta[k] for k in ("pool", "pool_at", "pool_how") if p.meta.get(k)}


class ClaudeParser:
    def __init__(self, max_text: int = 4000):
        self.max_text = max_text
        self.meta: dict[str, Any] = {"pool_seen": True}   # cwd, git_branch, harness_version, title, name, model,
                                                # permission_mode, started_at, last_activity, session_id, pool*;
                                                # pool_seen: read since the pool was tracked (no catch-up needed)
        self._done: list[Turn] = []
        self._cur: Turn | None = None
        self._n = 0
        self._tools: dict[str, str] = {}        # pending tool_use id -> tool name
        self._pending_events: list[str] = []    # events seen before the next turn opens
        self._pending_mid: list[str] = []       # queued_command texts seen before it, which are its arrivals too
        self._usage_ids: dict[str, dict[str, int]] = {}   # this turn's API replies (message.id) -> the usage counted
        self._reply: dict[str, Any] | None = None    # the API reply still streaming: {id, start, end, out, model}
        self._trigger: float | None = None           # epoch of the last entry that could start a reply
        self._calls: list[dict[str, Any]] = []       # completed replies awaiting drain_calls()
        self._counted: list[str] = []                # message ids already made calls (the last COUNTED_KEEP)
        self.bad_lines = 0

    # -- persistence -------------------------------------------------------------------------------------------
    def state(self) -> dict[str, Any]:
        return {"meta": self.meta, "cur": self._cur.to_dict() if self._cur else None, "n": self._n,
                "tools": self._tools, "pending": self._pending_events, "pending_mid": self._pending_mid,
                "bad": self.bad_lines, "usage_ids": self._usage_ids,
                "reply": self._reply, "trigger": self._trigger, "counted": self._counted}

    @classmethod
    def from_state(cls, st: dict[str, Any], max_text: int = 4000) -> "ClaudeParser":
        p = cls(max_text)
        p.meta = st["meta"]; p._n = st["n"]; p._tools = st["tools"]; p._pending_events = st["pending"]
        p._pending_mid = list(st.get("pending_mid") or [])      # arrivals before the first turn opened
        if str(p.meta.get("first_prompt", "")).startswith("<"):      # cached from before the wrapper filter
            p.meta.pop("first_prompt")
        p.bad_lines = st["bad"]
        p._usage_ids = st.get("usage_ids") or {}
        p._reply = st.get("reply")                     # a reply still streaming when the collector stopped, and
        p._trigger = st.get("trigger")                 # the entry that triggered it (older states: nothing open)
        p._counted = list(st.get("counted") or [])
        p._cur = Turn.from_dict(st["cur"]) if st["cur"] else None
        return p

    # -- output ------------------------------------------------------------------------------------------------
    def drain(self) -> list[Turn]:
        """Completed turns since the last drain. The open turn is available as ``current``."""
        out, self._done = self._done, []
        return out

    @property
    def current(self) -> Turn | None:
        return self._cur

    def drain_calls(self) -> list[dict[str, Any]]:
        """Call records for the API replies that completed since the last drain — ``end``/``dur_s``/``out``/``model``,
        no ``agent`` key: the parser doesn't know which profile ran the session. The reply still streaming isn't one
        yet and stays for the next drain."""
        out, self._calls = self._calls, []
        return out

    def finish(self) -> None:
        """Session is over (file no longer live): close the open turn, and with it whatever reply it left open —
        nothing else is coming to close it, and its last line's timestamp is when that reply stopped."""
        if self._cur is not None:
            self._close(self._cur.ended_at)
        self._close_reply()

    # -- feeding -----------------------------------------------------------------------------------------------
    def feed(self, e: dict[str, Any], offset_end: int) -> None:
        t = e.get("type")
        ts = e.get("timestamp")
        if isinstance(ts, str):
            self.meta["last_activity"] = ts
            self.meta.setdefault("started_at", ts)
        for k_src, k_dst in (("cwd", "cwd"), ("gitBranch", "git_branch"), ("version", "harness_version"),
                             ("sessionId", "session_id")):
            v = e.get(k_src)
            if isinstance(v, str) and v and (k_dst == "git_branch" or k_dst not in self.meta):
                self.meta[k_dst] = v
        if t in ("user", "system") and isinstance(ts, str) and not e.get("isSidechain"):
            # A prompt, a tool result or the harness closing the turn is what ended the reply before it, and what
            # triggered the one after. Lines written beside the timeline (a title, cost state, a summary) are no such
            # thing: one landing between an assistant's blocks would otherwise split that reply into two calls. (With
            # parallel tool calls a tool result can land while the same reply is still streaming its next tool_use;
            # that late line is dropped by the counted-ids guard in _reply_line rather than opening a phantom call.)
            self._close_reply()
            self._trigger = _epoch(ts)
        if t == "user":
            self._user(e, offset_end)
        elif t == "assistant":
            self._assistant(e, offset_end)
        elif t == "system":
            self._system(e, offset_end)
        elif t == "ai-title":
            self.meta.setdefault("title", e.get("aiTitle", ""))
            if not self.meta.get("custom_title"):
                self.meta["title"] = e.get("aiTitle", "") or self.meta.get("title", "")
        elif t == "custom-title":
            self.meta["title"] = e.get("customTitle", "") or self.meta.get("title", "")
            self.meta["custom_title"] = True
        elif t == "agent-name":
            self.meta["name"] = e.get("agentName", "") or self.meta.get("name", "")
        elif t == "permission-mode":
            self.meta["permission_mode"] = e.get("permissionMode", "") or self.meta.get("permission_mode", "")
        elif t == "attachment":
            self._attachment(e, offset_end)

    # -- helpers -----------------------------------------------------------------------------------------------
    def _event(self, name: str, offset_end: int, ts: str | None) -> None:
        if self._cur is not None:
            self._cur.events.append(name); self._touch(offset_end, ts)
        else:
            self._pending_events.append(name)

    def _touch(self, offset_end: int, ts: str | None) -> None:
        assert self._cur is not None
        self._cur.offset_end = offset_end
        if ts:
            self._cur.ended_at = ts

    def _close(self, ts: str | None) -> None:
        cur = self._cur
        if cur is None:
            return
        cur.complete = True
        if ts and not cur.ended_at:
            cur.ended_at = ts
        text = cur.assistant_text.rstrip()
        if text.endswith("?") and not any(a.kind in ("question", "plan") and not a.answered for a in cur.asks):
            last = text.rsplit("\n", 1)[-1].strip()
            cur.asks.append(Ask("plain", trim(last, 400), f"{cur.idx}:plain"))
        self._done.append(cur)
        self._cur = None

    def _close_reply(self) -> None:
        """The open API reply ended (the entry after its last block arrived, or the session closed): keep it as a
        call record when it actually produced tokens over a span of time."""
        r = self._reply
        self._reply = None
        if not r:
            return
        if r.get("id"):
            self._counted = (self._counted + [r["id"]])[-COUNTED_KEEP:]
        start, end, out = r.get("start"), r.get("end"), r.get("out")
        if not (isinstance(out, int) and out > 0 and isinstance(start, float) and isinstance(end, float)
                and end > start):
            return
        self._calls.append({"end": _iso(end), "dur_s": round(end - start, 3), "out": out,
                            "model": r.get("model") or ""})

    def _reply_line(self, e: dict[str, Any]) -> None:
        """Fold one assistant line into the API reply it belongs to. Every line of a reply repeats its usage and
        ``output_tokens`` is final on the last one, so the reply's numbers are simply the latest line's."""
        msg = e.get("message") or {}
        ts = _epoch(e.get("timestamp"))
        mid = msg.get("id")
        mid = mid if isinstance(mid, str) else ""
        if mid and mid in self._counted:
            return     # already counted: a parallel tool call's late tool_use after a result, or a replayed line
        if self._reply is not None and ((mid and self._reply["id"] and self._reply["id"] != mid)
                                        or (ts is not None and ts < self._reply["end"])):
            # a different message.id, or a line that predates the open reply (a resumed file replaying an older
            # turn): the reply we were holding is over, and this one starts fresh from the last trigger we saw
            self._close_reply()
        if self._reply is None:
            # the request went out when the entry before it arrived; a reply whose first line we found without one
            # (resumed mid-file) starts at that line's own timestamp, and never later than it
            start = min((t for t in (ts, self._trigger) if t is not None), default=None)
            self._reply = {"id": mid, "start": start, "end": ts or 0.0, "out": 0, "model": ""}
        r = self._reply
        if mid:
            r["id"] = mid
        if ts is not None:
            r["end"] = max(r["end"], ts)
        u = msg.get("usage")
        if isinstance(u, dict) and isinstance(u.get("output_tokens"), int):
            r["out"] = u["output_tokens"]
        model = msg.get("model")
        if isinstance(model, str) and model:
            r["model"] = model

    def _open(self, e: dict[str, Any], text: str, origin: str, offset_end: int) -> None:
        stripped = text.lstrip()
        m = _CMD.search(text)
        if m:                                                # "/compact", "/model" …: an operator action, not a prompt
            self._event(f"slash_command:{m.group(1)}", offset_end, e.get("timestamp")); return
        if stripped.startswith(("<local-command-stdout>", "<local-command-caveat>")):
            return                                           # output of such a command; nothing to track
        if stripped.startswith("[Request interrupted by user"):
            self._event("interrupted", offset_end, e.get("timestamp")); return   # Esc: ends that turn, says nothing
        if stripped.startswith("<task-notification>") and origin == "human":
            origin = "task"                                  # background work reporting in, not the operator
        if self._cur is not None:
            # a new prompt answers any plain question left open by the previous turn — unless the "prompt" is a
            # ctxswitch delivery (a peer session's message, a task notification, an injected tool message): it
            # still closes and opens a turn, but the operator did not answer the question
            operator = not (inject.not_operator(text) or origin in ("peer", "task"))
            for a in (self._cur.asks if operator else []):
                if a.kind == "plain" and not a.answered:
                    a.answered, a.answer, a.answered_at = True, trim(text, 400), e.get("timestamp")
            self._close(e.get("timestamp"))
            # the plain-ask answer rule above runs before close adds its own; re-check the closed turn
            prev = self._done[-1]
            for a in (prev.asks if operator else []):
                if a.kind == "plain" and not a.answered:
                    a.answered, a.answer, a.answered_at = True, trim(text, 400), e.get("timestamp")
        events = self._pending_events; self._pending_events = []
        mid = self._pending_mid; self._pending_mid = []
        self._usage_ids = {}
        self._cur = Turn(idx=self._n, started_at=e.get("timestamp") or "", ended_at=e.get("timestamp"),
                         user_text=trim(text, self.max_text), user_origin=origin, assistant_text="",
                         events=events, mid_texts=mid, offset_end=offset_end)
        self._n += 1
        first = text.strip().splitlines()[0] if text.strip() else ""
        if not self.meta.get("first_prompt") and origin == "human" and first and not first.startswith("<"):
            self.meta["first_prompt"] = trim(first, 120)

    def _user(self, e: dict[str, Any], offset_end: int) -> None:
        if e.get("isSidechain"):
            return
        if e.get("isCompactSummary"):
            self._event("compaction", offset_end, e.get("timestamp")); return
        msg = e.get("message") or {}
        content = msg.get("content")
        origin_kind = ((e.get("origin") or {}).get("kind")) or ""
        if isinstance(content, str):
            if e.get("isMeta") and origin_kind != "peer":
                self._event("meta_input", offset_end, e.get("timestamp")); return
            origin = "peer" if origin_kind == "peer" else "task" if origin_kind == "task-notification" else "human"
            self._open(e, content, origin, offset_end); return
        if not isinstance(content, list):
            return
        texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
        results = [c for c in content if isinstance(c, dict) and c.get("type") == "tool_result"]
        if results:
            self._tool_results(e, results, offset_end)
        if texts and not results:
            if e.get("isMeta") and origin_kind != "peer":
                self._event("meta_input", offset_end, e.get("timestamp")); return
            origin = "peer" if origin_kind == "peer" else "task" if origin_kind == "task-notification" else "human"
            self._open(e, "\n".join(texts), origin, offset_end)

    def _tool_results(self, e: dict[str, Any], results: list[dict], offset_end: int) -> None:
        cur = self._cur
        tur = e.get("toolUseResult")
        # One pass over the whole entry: when a turn ran `saint-pool on` and a grep in the same entry quotes the
        # script, the entry's own last line is the one that stands.
        said = self._pool_says("\n".join(_result_text(r) for r in results))
        if said:
            self.meta["pool"], self.meta["pool_how"] = said, "command"
            if isinstance(e.get("timestamp"), str):
                self.meta["pool_at"] = e["timestamp"]
        for r in results:
            tid = r.get("tool_use_id", "")
            name = self._tools.pop(tid, "")
            if cur is None:
                continue
            if r.get("is_error"):
                cur.tally.errors += 1
            text = _result_text(r)
            ask = next((a for a in cur.asks if a.ref == tid), None)
            if ask is None:
                continue
            if name == "AskUserQuestion" or ask.kind == "question":
                answers = tur.get("answers") if isinstance(tur, dict) else None
                if isinstance(answers, dict) and answers:
                    ans = "; ".join(f"{q}: {a}" for q, a in answers.items())
                else:
                    ans = text
                ask.answered, ask.answer, ask.answered_at = True, trim(ans, 1000), e.get("timestamp")
            elif ask.kind == "plan":
                if text.startswith(PLAN_REJECTED) or r.get("is_error"):
                    m = _REJECT_FEEDBACK.search(text)
                    ask.answer = "rejected: " + trim(m.group(1).strip() if m else text, 1000)
                else:
                    ask.answer = "approved"
                ask.answered, ask.answered_at = True, e.get("timestamp")
        if cur is not None:
            self._touch(offset_end, e.get("timestamp"))

    def _attachment(self, e: dict[str, Any], offset_end: int) -> None:
        """The two attachments that carry news: the SessionStart hook's own stdout, which is where a Claude session
        learns about the local Qwen pool (or, printing nothing, that there's nothing to learn), and a queued_command's
        text, which is what reached the session while the turn was still running."""
        if e.get("isSidechain"):
            return
        a = e.get("attachment") or {}
        if not isinstance(a, dict):
            return
        if a.get("type") == "queued_command":
            self._mid_turn(a, e.get("timestamp"), offset_end)
            return
        if a.get("type") != "hook_success" or a.get("hookEvent") != "SessionStart":
            return
        if not str(a.get("command", "")).endswith("saint-pool --hook"):
            return
        out = a.get("stdout")
        out = out if isinstance(out, str) else ""
        state = "off" if not out.strip() else next((s for s, rx in _POOL_HOOK if rx.search(out)), "")
        if not state:
            return
        how = str(a.get("hookName", "")).partition(":")[2] or "startup"      # "SessionStart:resume" -> "resume"
        self.meta["pool"], self.meta["pool_how"] = state, how
        if isinstance(e.get("timestamp"), str):
            self.meta["pool_at"] = e["timestamp"]

    def _mid_turn(self, a: dict[str, Any], ts: str | None, offset_end: int) -> None:
        """A ``queued_command`` attachment: what the harness ran *inside* the running turn — a ctxswitch message to a
        busy session, a background task's notification, an operator's follow-up typed while the agent worked. Its
        ``prompt`` is the text as the harness rendered it; a peer delivery also keeps the message itself in
        ``origin.body``, header and any routing prefix cut off. Both go on the turn, and a message reaching a session
        that never goes idle appears nowhere else: without this the hub would wait for a prompt that never comes."""
        texts = [a.get("prompt")]
        origin = a.get("origin")
        if isinstance(origin, dict):
            texts.append(origin.get("body"))
        for t in texts:
            if not isinstance(t, str) or not t.strip():
                continue
            t = trim(t, MID_TEXT_CHARS)
            dest = self._cur.mid_texts if self._cur is not None else self._pending_mid
            if t in dest:                                  # the same arrival written twice (body == prompt)
                continue
            dest.append(t)
            del dest[:-MID_KEEP]                           # a long turn's queue can't grow the state without bound
            if self._cur is not None:
                self._touch(offset_end, ts)

    @staticmethod
    def _pool_says(text: str) -> str:
        """What the operator's own `saint-pool on|off|status` output says, the last line that means anything."""
        last, at = "", -1
        for state, rx in _POOL_CMD:
            for m in rx.finditer(text):
                if m.start() > at:
                    last, at = state, m.start()
        return last

    def _assistant(self, e: dict[str, Any], offset_end: int) -> None:
        if e.get("isSidechain"):
            return
        msg = e.get("message") or {}
        model = msg.get("model")
        if isinstance(model, str) and model:
            self.meta["model"] = model
        self._reply_line(e)
        if self._cur is None:
            # assistant output with no prompt we saw (resumed mid-file): open an anonymous turn
            self._open(e, "", "unknown", offset_end)
        cur = self._cur
        assert cur is not None
        if isinstance(msg.get("usage"), dict):
            # One API reply is written as several lines (thinking, text, each tool call), every one repeating the
            # reply's usage: count each message.id once, its latest line's figures replacing the earlier ones.
            u = {k: v for k, v in ((dst, msg["usage"].get(src)) for dst, src in _USAGE_MAP) if isinstance(v, int)}
            mid = msg.get("id")
            prev = self._usage_ids.get(mid, {}) if isinstance(mid, str) else {}
            add_usage(cur, {k: u.get(k, 0) - prev.get(k, 0) for k in USAGE_KEYS}, tuple((k, k) for k in USAGE_KEYS))
            if isinstance(mid, str):
                self._usage_ids[mid] = u
        if isinstance(model, str) and model:
            cur.model = model
        content = msg.get("content")
        if isinstance(content, str):
            if content.strip():
                cur.assistant_text = trim(content, self.max_text)
        elif isinstance(content, list):
            for c in content:
                if not isinstance(c, dict):
                    continue
                if c.get("type") == "text" and c.get("text", "").strip():
                    cur.assistant_text = trim(c["text"], self.max_text)
                elif c.get("type") == "tool_use":
                    name = c.get("name", ""); tid = c.get("id", "")
                    self._tools[tid] = name
                    if name in EDIT_TOOLS: cur.tally.edits += 1
                    elif name == "Bash": cur.tally.bash += 1
                    elif name in READ_TOOLS: cur.tally.reads += 1
                    elif name in AGENT_TOOLS: cur.tally.agents += 1
                    else: cur.tally.other += 1
                    inp = c.get("input") or {}
                    if name == "AskUserQuestion":
                        cur.asks.append(Ask("question", question_text(inp.get("questions")), tid))
                    elif name == "ExitPlanMode":
                        cur.asks.append(Ask("plan", PLAN_ASK, tid))
        self._touch(offset_end, e.get("timestamp"))

    def _system(self, e: dict[str, Any], offset_end: int) -> None:
        sub = e.get("subtype")
        ts = e.get("timestamp")
        if sub == "turn_duration":
            if self._cur is not None:
                self._touch(offset_end, ts)
                self._cur.complete = True      # harness closed the turn; stays open for peer follow-ups
        elif sub == "compact_boundary":
            self._event("compaction", offset_end, ts)
        elif sub == "api_error":
            self._event("api_error", offset_end, ts)
        elif sub in ("away_summary", "local_command", "scheduled_task_fire", "model_refusal_no_fallback"):
            self._event(sub, offset_end, ts)
