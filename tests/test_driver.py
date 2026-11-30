"""SessionDriver against a scripted fake Managed Agents session (no network)."""

import itertools
import queue
import threading
from types import SimpleNamespace

import httpx
import pytest

import bankdesk.agents.driver as driver_mod
from bankdesk.agents.driver import SessionDriver


class Ev(SimpleNamespace):
    def model_dump(self, mode="json"):
        out = {}
        for k, v in vars(self).items():
            out[k] = v.model_dump() if isinstance(v, Ev) else v
        return out


_ids = itertools.count(1)


def ev(type_, **kw):
    return Ev(id=f"sevt_{next(_ids)}", type=type_, **kw)


def idle(reason):
    return ev("session.status_idle", stop_reason=Ev(type=reason))


class FakeSession:
    """Plays a script: each event we send can trigger the next batch of agent events."""

    def __init__(self, script, drop_after=None):
        self.script = script  # callable(sent_event) -> list[Ev]
        self.log: list[Ev] = []
        self.sent: list[dict] = []
        self.q: queue.Queue = queue.Queue()
        self.drop_after = drop_after  # drop the first stream after N events
        self.streams_opened = 0
        self.lock = threading.Lock()

    def emit(self, events):
        for e in events:
            with self.lock:
                self.log.append(e)
            self.q.put(e)

    # client.beta.sessions.events.*
    def stream(self, session_id):
        self.streams_opened += 1
        first = self.streams_opened == 1
        fake = self

        class _S:
            def __enter__(self_inner):
                return self_inner

            def __exit__(self_inner, *a):
                return False

            def __iter__(self_inner):
                n = 0
                while True:
                    e = fake.q.get(timeout=5)
                    n += 1
                    yield e
                    if first and fake.drop_after and n >= fake.drop_after:
                        raise httpx.ReadError("stream dropped")

        return _S()

    def list(self, session_id, order="asc", limit=100):
        with self.lock:
            return list(self.log)

    def send(self, session_id, events):
        for e in events:
            self.sent.append(e)
            echo = Ev(id=f"sevt_{next(_ids)}", **{k: v for k, v in e.items()})
            with self.lock:
                self.log.append(echo)
            self.emit(self.script(e))


def make_client(fake):
    return SimpleNamespace(beta=SimpleNamespace(sessions=SimpleNamespace(events=fake)))


class Run:
    def __init__(self):
        self.lines = []

    def append(self, name, obj):
        self.lines.append((name, obj))


def tool_script(e):
    if e["type"] == "user.message":
        return [
            ev("session.status_running"),
            ev("agent.custom_tool_use", name="edgar_company", input={"ticker": "IRON"}),
            idle("requires_action"),
        ]
    if e["type"] == "user.custom_tool_result":
        return [
            ev("agent.message", content=[Ev(type="text", text="done")]),
            ev("span.model_request_end", model_usage=Ev(input_tokens=10, output_tokens=5,
                                                        cache_read_input_tokens=100, cache_creation_input_tokens=0)),
            idle("end_turn"),
        ]
    return []


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(driver_mod.time, "sleep", lambda s: None)


def test_answers_custom_tool_and_stops_on_end_turn():
    fake = FakeSession(tool_script)
    calls = []

    def handler(name, args):
        calls.append((name, args))
        return '{"cik": 1816736}', False

    d = SessionDriver(make_client(fake), "sesn_1", Run(), handler, echo=False)
    stop = d.run_session([{"type": "user.message", "content": [{"type": "text", "text": "go"}]}])
    assert stop == "end_turn"
    assert calls == [("edgar_company", {"ticker": "IRON"})]
    results = [s for s in fake.sent if s["type"] == "user.custom_tool_result"]
    assert len(results) == 1 and results[0]["is_error"] is False
    assert d.model_usage["cache_read_input_tokens"] == 100 and d.tool_calls == 1


def test_reconnect_after_drop_does_not_double_answer():
    fake = FakeSession(tool_script, drop_after=2)  # drop right after the custom_tool_use
    calls = []
    d = SessionDriver(make_client(fake), "sesn_1", Run(), lambda n, a: (calls.append(n) or "{}", False), echo=False)
    stop = d.run_session([{"type": "user.message", "content": []}])
    assert stop == "end_turn"
    assert fake.streams_opened >= 2
    assert calls == ["edgar_company"]
    assert sum(1 for s in fake.sent if s["type"] == "user.custom_tool_result") == 1


def test_budget_reached_stops():
    def script(e):
        return [ev("session.usage", list_cost={"amount": "500"}), idle("budget_reached")] if e["type"] == "user.message" else []

    d = SessionDriver(make_client(FakeSession(script)), "s", Run(), lambda n, a: ("{}", False), echo=False)
    assert d.run_session([{"type": "user.message", "content": []}]) == "budget_reached"


def test_on_idle_follow_up_is_sent_once():
    turns = {"n": 0}

    def script(e):
        if e["type"] == "user.message":
            turns["n"] += 1
            return [idle("end_turn")]
        return []

    nudges = []

    def on_idle(reason):
        if not nudges:
            nudges.append(reason)
            return [{"type": "user.message", "content": [{"type": "text", "text": "submit it"}]}]
        return None

    fake = FakeSession(script)
    d = SessionDriver(make_client(fake), "s", Run(), lambda n, a: ("{}", False), on_idle=on_idle, echo=False)
    assert d.run_session([{"type": "user.message", "content": []}]) == "end_turn"
    assert turns["n"] == 2 and nudges == ["end_turn"]
