"""Drive one Managed Agents session: stream its events, answer custom tool calls, stop cleanly.

The loop in plain terms:
- Open the event stream first, then send the kickoff, so no early event is missed.
- When the agent calls a custom tool, the session waits; we run the tool on a worker thread
  (our code, our rate limits) and send the result back.
- The stream has no replay. On every (re)connect we also read the session's event history and
  skip events already handled (by event id), so a dropped connection never strands a tool call.
- Idle with stop_reason requires_action means "waiting on you" (keep going). Idle for any other
  reason (end_turn, budget_reached, retries_exhausted) or terminated ends the run, after the
  caller's on_idle hook gets one chance to send a follow-up.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable, Iterable

import anthropic
import httpx

from bankdesk.agents.runlog import RunRecord

ToolHandler = Callable[[str, dict], tuple[str, bool]]
IdleHook = Callable[[str], "list[dict] | None"]

_USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


class SessionDriver:
    def __init__(
        self,
        client: anthropic.Anthropic,
        session_id: str,
        run: RunRecord,
        on_custom_tool: ToolHandler,
        on_idle: IdleHook | None = None,
        max_wall_seconds: float = 3600,
        tool_workers: int = 4,
        echo: bool = True,
    ):
        self.client = client
        self.sid = session_id
        self.run = run
        self.on_custom_tool = on_custom_tool
        self.on_idle = on_idle or (lambda _reason: None)
        self.max_wall_seconds = max_wall_seconds
        self.echo = echo
        self.seen: set[str] = set()
        self.answered: set[str] = set()
        self.pending: dict[str, Future] = {}
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=tool_workers, thread_name_prefix="tool")
        self.model_usage = {k: 0 for k in _USAGE_KEYS}
        self.model_requests = 0
        self.tool_calls = 0
        self.last_usage_event: dict | None = None
        self.errors: list[dict] = []
        self._t0 = time.monotonic()

    # -- public --------------------------------------------------------------------------

    def run_session(self, first_events: list[dict]) -> str:
        """Send first_events and drive the session to a stop. Returns the stop reason."""
        sent_first = False
        failures = 0
        try:
            while True:
                try:
                    with self.client.beta.sessions.events.stream(session_id=self.sid) as stream:
                        result = self._consume(self._history())
                        if result:
                            return result
                        if not sent_first:
                            self._send(first_events)
                            sent_first = True
                        result = self._consume(stream)
                        if result:
                            return result
                    failures = 0  # stream closed cleanly without a stop; reconnect
                except (anthropic.APIConnectionError, anthropic.InternalServerError, httpx.TransportError) as e:
                    failures += 1
                    self._say(f"\n[stream dropped: {type(e).__name__}; reconnect {failures}]")
                    if failures > 8:
                        raise
                    time.sleep(min(2**failures, 30))
        finally:
            self._pool.shutdown(wait=True)

    # -- internals -----------------------------------------------------------------------

    def _history(self) -> Iterable[Any]:
        events = list(self.client.beta.sessions.events.list(session_id=self.sid, order="asc", limit=100))
        with self._lock:
            for ev in events:
                if ev.type == "user.custom_tool_result":
                    self.answered.add(ev.custom_tool_use_id)
        return events

    def _consume(self, events: Iterable[Any]) -> str | None:
        for ev in events:
            eid = getattr(ev, "id", None)
            if eid is not None:
                if eid in self.seen:
                    continue
                self.seen.add(eid)
            self.run.append("events.jsonl", ev.model_dump(mode="json"))
            stop = self._dispatch(ev)
            if stop:
                return stop
            if time.monotonic() - self._t0 > self.max_wall_seconds:
                self._say("\n[wall-clock limit reached; interrupting]")
                self._send([{"type": "user.interrupt"}])
                return "wall_clock_limit"
        return None

    def _dispatch(self, ev: Any) -> str | None:
        t = ev.type
        if t == "agent.custom_tool_use":
            self._start_tool(ev)
        elif t == "user.custom_tool_result":
            with self._lock:
                self.answered.add(ev.custom_tool_use_id)
        elif t == "agent.message":
            for block in getattr(ev, "content", []) or []:
                if getattr(block, "type", "") == "text":
                    self._say(block.text, end="")
            self._say("")
        elif t == "agent.tool_use":
            self._say(f"  [sandbox {getattr(ev, 'name', '?')}]")
            if getattr(ev, "evaluated_permission", None) == "ask":
                # Nobody approves calls in an unattended run; deny with a reason.
                self._send([{
                    "type": "user.tool_confirmation",
                    "tool_use_id": ev.id,
                    "result": "deny",
                    "deny_message": "No approver is watching this run; use the custom tools for data.",
                }])
        elif t == "span.model_request_end":
            self.model_requests += 1
            mu = getattr(ev, "model_usage", None)
            for k in _USAGE_KEYS:
                self.model_usage[k] += int(getattr(mu, k, 0) or 0)
        elif t == "session.usage":
            self.last_usage_event = ev.model_dump(mode="json")
        elif t == "session.error":
            err = ev.model_dump(mode="json")
            self.errors.append(err)
            self._say(f"\n[session error] {err}")
        elif t == "session.status_idle":
            reason = getattr(getattr(ev, "stop_reason", None), "type", "unknown")
            if reason == "requires_action":
                return None
            self._wait_for_tools()
            follow_up = self.on_idle(reason)
            if follow_up:
                self._send(follow_up)
                return None
            return reason
        elif t == "session.status_terminated":
            return "terminated"
        return None

    def _start_tool(self, ev: Any) -> None:
        with self._lock:
            if ev.id in self.answered or ev.id in self.pending:
                return
            self.tool_calls += 1
        name, args = ev.name, dict(ev.input or {})
        self._say(f"  [tool {name}] {_short(args)}")

        def work() -> None:
            try:
                text, is_error = self.on_custom_tool(name, args)
            except Exception as e:  # a handler bug must not strand the session
                text, is_error = f'{{"error": "HOST_TOOL_FAILURE", "detail": "{type(e).__name__}: {e}"}}', True
            self._send([{
                "type": "user.custom_tool_result",
                "custom_tool_use_id": ev.id,
                "content": [{"type": "text", "text": text}],
                "is_error": is_error,
            }])
            with self._lock:
                self.answered.add(ev.id)
                self.pending.pop(ev.id, None)

        with self._lock:
            self.pending[ev.id] = self._pool.submit(work)

    def _wait_for_tools(self) -> None:
        with self._lock:
            futures = list(self.pending.values())
        for f in futures:
            f.result()

    def _send(self, events: list[dict]) -> None:
        for attempt in range(1, 4):
            try:
                self.client.beta.sessions.events.send(session_id=self.sid, events=events)
                return
            except (anthropic.APIConnectionError, anthropic.InternalServerError) as e:
                if attempt == 3:
                    raise
                time.sleep(2 * attempt)

    def _say(self, text: str, end: str = "\n") -> None:
        if self.echo:
            print(text, end=end, flush=True)


def _short(args: dict, limit: int = 120) -> str:
    s = ", ".join(f"{k}={v!r}" for k, v in args.items())
    return s if len(s) <= limit else s[: limit - 3] + "..."
