"""The execution of a tool call (0.9.0): /ready never blocks /health, a bounded number of calls
at once with ``busy`` past it, the call's budget held whatever its thread waits on, the Trino
queries of a call cancelled when its client leaves, and the rate limits per caller and per
client. Each guarantee has a test that fails without it."""

import asyncio
import json
import threading
import time

import anyio
import httpx
import pytest
from mcp.types import CallToolResult

import akko_mcp_trino.trino_client as tc
from akko_mcp_trino.audit import AuditEvent, InMemoryAudit, RefusalEvent, current_call
from akko_mcp_trino.auth import Principal
from akko_mcp_trino.config import (
    DEFAULT_MAX_CONCURRENT_CALLS,
    DEFAULT_MAX_CONCURRENT_CALLS_PER_CALLER,
    DEFAULT_RATE_LIMIT_CALLER_BURST,
    DEFAULT_RATE_LIMIT_CALLER_PER_MINUTE,
    DEFAULT_RATE_LIMIT_CLIENT_PER_MINUTE,
    DEFAULT_READY_CACHE_SECONDS,
    DEFAULT_READY_TIMEOUT_SECONDS,
    Config,
)
from akko_mcp_trino.errors import BUSY_RETRY_SECONDS
from akko_mcp_trino.execution import (
    PRUNE_SECONDS,
    CallGate,
    Refusal,
    TokenBuckets,
    cancel_call,
    default_gate,
)
from akko_mcp_trino.health import ReadinessProbe, build_health_app
from akko_mcp_trino.identity import reset_current_principal, set_current_principal
from akko_mcp_trino.metrics import Metrics
from akko_mcp_trino.server import build_server
from akko_mcp_trino.tools import CANCELLED, audited
from tests.tool_doubles import core_config


def _value(metrics, name, **labels):
    return metrics.registry.get_sample_value(name, labels or None) or 0


def _payload(result):
    assert isinstance(result, CallToolResult) and result.is_error is True
    return json.loads(result.content[0].text)


def _as(subject, coro, client_id=""):
    """Await ``coro()`` as the verified ``subject`` of application ``client_id``."""

    async def run():
        token = set_current_principal(Principal(subject=subject, client_id=client_id))
        try:
            return await coro()
        finally:
            reset_current_principal(token)

    return run()


def _until(check, seconds=5.0):
    end = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < end, "the condition never came"
        time.sleep(0.01)


# ---- /ready runs out of the event loop: /health never waits on Trino


class _FrozenTrino:
    """A Trino that accepts and never answers: the probe waits until released."""

    def __init__(self):
        self.release = threading.Event()
        self.timeouts = []

    def ping(self, timeout=5.0):
        self.timeouts.append(timeout)
        self.release.wait(10)
        raise TimeoutError("read timed out")


def test_health_answers_at_once_while_ready_waits_on_a_trino_that_never_answers():
    """In 0.8.6 /ready pinged Trino in the event loop /health answers on: a frozen Trino froze
    /health, and the liveness probe restarted the pod in a loop."""
    trino = _FrozenTrino()
    app = build_health_app(trino, timeout=0.5, cache_seconds=60)

    async def scenario():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://pod") as http:
            ready = asyncio.ensure_future(http.get("/ready"))
            await asyncio.sleep(0.05)
            start = time.perf_counter()
            health = await http.get("/health")
            took = time.perf_counter() - start
            started = time.perf_counter()
            answered = await ready
            return health, took, answered, time.perf_counter() - started

    try:
        health, took, ready, ready_took = asyncio.run(scenario())
    finally:
        trino.release.set()
    assert health.status_code == 200 and took < 0.1
    assert ready.status_code == 503 and ready.json() == {
        "status": "error",
        "reason": "trino_timeout",
    }
    assert ready_took < 0.5 + 0.3, "/ready answers within its own timeout"
    assert trino.timeouts == [0.5], "the probe's queries are bounded by the same time"


def test_one_probe_runs_at_a_time_and_a_frozen_trino_holds_one_thread_only():
    trino = _FrozenTrino()
    now = [0.0]
    probe = ReadinessProbe(trino, timeout=0.05, cache_seconds=1, clock=lambda: now[0])
    try:
        for _ in range(3):
            now[0] += 2  # past the cache: each check would start a probe
            assert asyncio.run(probe.check())[0] == "trino_timeout"
        assert len(trino.timeouts) == 1, "no second probe while the first still waits"
    finally:
        trino.release.set()
    _until(lambda: probe._pending is None)
    now[0] += 0.5  # the ended probe's answer is kept
    code, exc = asyncio.run(probe.check())
    assert code == "trino_timeout" and "read timed out" in str(exc)


class _CountingTrino:
    def __init__(self, fail=False):
        self.pings, self.fail = 0, fail

    def ping(self, timeout=5.0):
        self.pings += 1
        if self.fail:
            raise PermissionError("refused")


def test_the_answer_of_ready_is_kept_for_its_cache_time():
    trino = _CountingTrino()
    now = [100.0]
    probe = ReadinessProbe(trino, timeout=1, cache_seconds=5, clock=lambda: now[0])
    assert asyncio.run(probe.check()) == ("ready", None)
    now[0] += 4
    assert asyncio.run(probe.check()) == ("ready", None)
    assert trino.pings == 1
    now[0] += 2
    trino.fail = True
    code, _ = asyncio.run(probe.check())
    assert (code, trino.pings) == ("identity_refused", 2)


def test_a_probe_that_ends_before_it_is_waited_for_answers_at_once():
    class _Instant(ReadinessProbe):
        async def check(self):  # the probe ends before the wait: its answer, no wait
            with self._lock:
                self._pending = self._thread.submit(self._probe)
            _until(self._pending.done)
            return await super().check()

    trino = _CountingTrino()
    assert asyncio.run(_Instant(trino, cache_seconds=0).check()) == ("ready", None)


def test_the_readiness_settings_reach_the_probe(monkeypatch):
    seen = []
    monkeypatch.setattr(
        "akko_mcp_trino.health.ReadinessProbe.__init__",
        lambda self, client, timeout, cache, *, keep_seconds: (
            seen.append((timeout, cache, keep_seconds)) or None
        ),
    )
    build_health_app(_CountingTrino(), timeout=1.5, cache_seconds=7, keep_seconds=90)
    assert seen == [(1.5, 7, 90)]


def test_the_probe_bounds_every_query_and_request_of_trino(monkeypatch):
    """A probe as the server's account runs SELECT 1 within the probe's time, and the request
    to Trino waits no longer; in jwt mode, /v1/info is asked within it too."""
    seen = {}

    def connect(**kw):
        seen.update(kw)
        cur = type(
            "Cur",
            (),
            {
                "query_id": "q",
                "description": [("x",)],
                "execute": lambda self, sql, params=None: None,
                "fetchmany": lambda self, n: [(1,)],
                "cancel": lambda self: None,
            },
        )()
        return type("Conn", (), {"cursor": lambda self: cur})()

    monkeypatch.setattr(tc.trino.dbapi, "connect", connect)
    client = tc.TrinoClient(core_config(trino_http_scheme="http"))
    client.ping(0.7)
    assert seen["request_timeout"] == 0.7 and seen["max_attempts"] == 1
    timeouts = []

    class _Info:
        status_code = 200

        def json(self):
            return {"starting": False}

    monkeypatch.setattr(
        tc.httpx, "get", lambda url, verify, timeout: timeouts.append(timeout) or _Info()
    )
    cfg = core_config()
    tc.trino_info(cfg, True)
    token = tc._probing.set(1.25)
    try:
        tc.trino_info(cfg, True)
    finally:
        tc._probing.reset(token)
    assert timeouts == [tc.INFO_TIMEOUT_SECONDS, 1.25]
    assert tc.probe_timeout() is None


# ---- a query with a budget waits for Trino no longer than its budget


@pytest.mark.parametrize(
    ("budget", "request_timeout", "attempts"),
    [
        (0.0, 30.0, 3),  # no budget: the configured timeout and the client's attempts
        (100.0, 30.0, 3),
        (60.0, 30.0, 2),  # a Trino that never answers costs 60 s, not 90
        (45.0, 30.0, 1),
        (5.0, 5.0, 1),
    ],
)
def test_a_querys_requests_and_attempts_fit_in_its_budget(
    monkeypatch, budget, request_timeout, attempts
):
    seen = {}
    monkeypatch.setattr(tc.trino.dbapi, "connect", lambda **kw: seen.update(kw))
    client = tc.TrinoClient(core_config(trino_http_scheme="http", trino_request_timeout=30.0))
    client._connect("alice", budget=budget)
    assert (seen["request_timeout"], seen["max_attempts"]) == (request_timeout, attempts)


# ---- a bounded number of calls at once: busy past it, never a queue


def test_past_the_bound_a_call_is_refused_busy_at_once_never_queued():
    """In 0.8.6 a call past the SDK's 40 threads waited in a queue without a bound: a call that
    needed no Trino waited 80.7 s behind calls stuck on a frozen Trino."""
    release, started = threading.Event(), threading.Event()
    threads = []

    def stuck() -> str:
        threads.append(threading.current_thread().name)
        started.set()
        release.wait(10)
        return '{"rows": 1}'

    def quick() -> str:
        return '{"rows": 2}'

    audit, metrics = InMemoryAudit(), Metrics()
    gate = CallGate(1, metrics=metrics)
    slow_tool = audited(audit, stuck, gate=gate)
    quick_tool = audited(audit, quick, gate=gate)

    async def scenario():
        first = asyncio.ensure_future(_as("alice", slow_tool))
        await asyncio.to_thread(started.wait, 5)
        assert _value(metrics, "mcp_trino_tool_calls_in_flight") == 1
        start = time.perf_counter()
        refused = await _as("bob", quick_tool, client_id="desk")
        took = time.perf_counter() - start
        release.set()
        return refused, took, await first, await quick_tool()

    refused, took, first, after = asyncio.run(scenario())
    assert took < 0.1
    assert _payload(refused) == {
        "error": "1 tool calls already run on this server",
        "kind": "busy",
        "hint": "Call again in 2 s or more.",
        "retry_after_seconds": BUSY_RETRY_SECONDS,
    }
    assert first == '{"rows": 1}' and after == '{"rows": 2}'
    assert threads[0].startswith("mcp-tool"), "tools run in the gate's threads, not the SDK's"
    refusal = next(e for e in audit.events if isinstance(e, RefusalEvent))
    assert refusal.as_dict() | {"ts": "", "request_id": ""} == {
        "ts": "",
        "event": "refused",
        "request_id": "",
        "reason": "busy",
        "status": 0,
        "client_ip": "",
        "subject": "bob",
        "client_id": "desk",
        "tool": "quick",
        "mcp_client": "",
        "identity_mode": "",
        "protocol_version": "",
        "rpc_id": "",
        "mcp_session": "",
        "trace_id": "",
        "parent_span_id": "",
        "trace_origin": "",
        "token_id": "",
    }
    assert [e.tool for e in audit.events if isinstance(e, AuditEvent)] == ["stuck", "quick"]
    assert _value(metrics, "mcp_trino_request_refusals_total", reason="busy") == 1
    _until(lambda: gate.running == 0)
    assert _value(metrics, "mcp_trino_tool_calls_in_flight") == 0


def test_a_slot_is_held_by_a_thread_until_it_really_ends():
    """A call answered at its deadline keeps its slot while its thread still runs: the bound
    counts the threads, and a frozen Trino never makes more of them than the bound."""
    release = threading.Event()

    def stuck() -> str:
        release.wait(10)
        return "{}"

    gate = CallGate(1, grace_seconds=0.01)
    tool = audited(None, stuck, budget_seconds=0.05, gate=gate)
    assert json.loads(asyncio.run(tool()))["kind"] == "time_budget"
    assert gate.running == 1
    assert _payload(asyncio.run(tool()))["kind"] == "busy"
    release.set()
    _until(lambda: gate.running == 0)
    assert json.loads(asyncio.run(audited(None, lambda: "{}", gate=gate)())) == {}


def test_one_caller_past_its_share_is_refused_and_the_others_are_served():
    """Without a share, one caller may hold every slot of the server."""
    audit, metrics = InMemoryAudit(), Metrics()
    config = core_config(max_concurrent_calls=4, max_concurrent_calls_per_caller=2)
    gate = CallGate.from_config(config, metrics)

    async def scenario():
        hold = asyncio.Event()

        async def waits() -> str:
            await hold.wait()
            return "{}"

        async def quick() -> str:
            return "{}"

        slow, fast = (audited(audit, tool, gate=gate) for tool in (waits, quick))
        held = [asyncio.ensure_future(_as("alice", slow)) for _ in range(2)]
        await asyncio.sleep(0.01)
        past, other = await _as("alice", fast), await _as("bob", fast)
        nameless = await fast()  # a call without a verified caller counts as another caller
        hold.set()
        return past, other, nameless, await asyncio.gather(*held), await _as("alice", fast)

    past, other, nameless, held, after = asyncio.run(scenario())
    assert _payload(past) == {
        "error": "2 of your tool calls already run on this server, the most one caller may run "
        "at once",
        "kind": "busy",
        "hint": "Wait for one of them to end, then call again (in 2 s or more).",
        "retry_after_seconds": BUSY_RETRY_SECONDS,
    }
    assert (other, nameless, held, after) == ("{}", "{}", ["{}", "{}"], "{}")
    (refusal,) = (e for e in audit.events if isinstance(e, RefusalEvent))
    assert (refusal.reason, refusal.subject, refusal.tool) == ("caller_busy", "alice", "quick")
    assert _value(metrics, "mcp_trino_request_refusals_total", reason="caller_busy") == 1
    assert (gate.running, gate._running_by) == (0, {})


def test_by_default_one_caller_may_take_every_slot():
    async def scenario():
        hold = asyncio.Event()

        async def waits() -> str:
            await hold.wait()
            return "{}"

        tool = audited(None, waits, gate=CallGate.from_config(core_config(max_concurrent_calls=3)))
        held = [asyncio.ensure_future(_as("alice", tool)) for _ in range(3)]
        await asyncio.sleep(0.01)
        past = await _as("alice", tool)
        hold.set()
        return past, await asyncio.gather(*held)

    past, held = asyncio.run(scenario())
    assert held == ["{}"] * 3 and "3 tool calls already run" in _payload(past)["error"]


def test_a_coroutine_tool_takes_a_slot_too():
    async def scenario():
        hold = asyncio.Event()
        gate = CallGate(1)

        async def waits() -> str:
            await hold.wait()
            return "{}"

        tool = audited(None, waits, gate=gate)
        first = asyncio.ensure_future(tool())
        await asyncio.sleep(0.01)
        refused = await tool()
        hold.set()
        return refused, await first, gate.running

    refused, first, running = asyncio.run(scenario())
    assert _payload(refused)["kind"] == "busy" and first == "{}" and running == 0


def test_the_gate_is_the_one_the_configuration_sets_and_reaches_every_tool(monkeypatch):
    gate = CallGate.from_config(core_config(max_concurrent_calls=3))
    assert gate._max == 3 and gate._threads._max_workers == 3
    seen = []

    def registrar(mcp, client):
        @mcp.tool()
        def plugin() -> str:
            seen.append(threading.current_thread().name)
            return "{}"

    mine = CallGate(2)
    mcp, _ = build_server(core_config(), extra_tool_registrars=[registrar], gate=mine)
    anyio.run(lambda: mcp.call_tool("plugin", {}))
    assert seen and seen[0].startswith("mcp-tool")
    assert default_gate() is default_gate() and default_gate()._max == DEFAULT_MAX_CONCURRENT_CALLS


def test_a_gate_that_cannot_start_the_call_frees_its_slot():
    gate = CallGate(1)

    def body():
        return "{}"

    async def scenario():
        gate._threads.shutdown()  # no thread to run it: the call fails, the slot is free
        with pytest.raises(RuntimeError):
            await audited(None, body, gate=gate)()
        return gate.running

    assert asyncio.run(scenario()) == 0


# ---- the call's budget counts from its arrival, whatever its thread waits on


def test_past_its_budget_a_call_answers_its_error_whatever_its_thread_waits_on():
    """In 0.8.6 a call on a frozen Trino answered at 91 s for a budget of 60, and the last of
    45 such calls at 182 s for a budget of 120: the budget started in the thread, and the
    answer waited on the Trino client's attempts."""
    release = threading.Event()
    seen = {}

    def stuck() -> str:
        seen["call"] = current_call()
        release.wait(10)
        return '{"rows": []}'

    audit = InMemoryAudit()
    tool = audited(audit, stuck, budget_seconds=0.3, gate=CallGate(2, grace_seconds=0.1))
    start = time.perf_counter()
    try:
        out = json.loads(asyncio.run(tool()))
        took = time.perf_counter() - start
    finally:
        release.set()
    assert 0.3 <= took < 0.3 + 0.1 + 0.3
    assert out["kind"] == "time_budget" and "0.3 s" in out["error"]
    assert seen["call"].cancellation.is_set(), "the call's Trino queries are cancelled"
    assert (audit.events[0].ok, audit.events[0].error) == (False, "CallTimeout")


def test_a_coroutine_tool_past_its_budget_is_stopped():
    stopped = []

    async def sleeps() -> str:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            stopped.append(True)
            raise
        return "{}"  # pragma: no cover - cancelled before

    tool = audited(None, sleeps, budget_seconds=0.05, gate=CallGate(1, grace_seconds=0.01))

    async def scenario():
        out = await tool()
        await asyncio.sleep(0.01)
        return out

    assert json.loads(asyncio.run(scenario()))["kind"] == "time_budget" and stopped == [True]


def test_a_call_without_budget_waits_for_its_tool():
    assert asyncio.run(audited(None, lambda: '{"a": 1}', gate=CallGate(1))()) == '{"a": 1}'


# ---- the client leaves: the call's Trino queries are cancelled


class _Running:
    """A Trino query that runs until it is cancelled."""

    query_id = "20261128_000000_00001_mcp"
    description = [("x",)]

    def __init__(self):
        self.fetching, self.cancelled = threading.Event(), threading.Event()

    def execute(self, sql, params=None):
        return None

    def fetchmany(self, n):
        self.fetching.set()
        assert self.cancelled.wait(5), "the query was never cancelled"
        raise RuntimeError("Query was canceled")

    def cancel(self):
        self.cancelled.set()


def _patch_running(monkeypatch):
    cur = _Running()
    monkeypatch.setattr(
        tc.trino.dbapi, "connect", lambda **kw: type("C", (), {"cursor": lambda self: cur})()
    )
    return cur


def test_a_call_whose_client_leaves_has_its_trino_query_cancelled(monkeypatch):
    """In 0.8.6 a client that hung up left its query running in Trino until its budget."""
    cur = _patch_running(monkeypatch)
    client = tc.TrinoClient(core_config(trino_http_scheme="http"))
    audit = InMemoryAudit()

    def reads() -> str:
        client.query("SELECT count(*) FROM big")
        return "{}"  # pragma: no cover - cancelled before

    tool = audited(audit, reads, budget_seconds=60, gate=CallGate(2))

    async def scenario():
        task = asyncio.ensure_future(tool())
        await asyncio.to_thread(cur.fetching.wait, 5)
        task.cancel()  # what the SDK does when the client closes the request
        with pytest.raises(asyncio.CancelledError):
            await task

    start = time.perf_counter()
    asyncio.run(scenario())
    assert cur.cancelled.wait(2) and time.perf_counter() - start < 2
    assert (audit.events[0].ok, audit.events[0].error) == (False, CANCELLED)


def test_on_the_real_sdk_a_cancelled_request_cancels_its_trino_query(monkeypatch):
    """The SDK cancels the handler's scope when the client closes the HTTP request or sends
    notifications/cancelled; the query the tool runs is cancelled in Trino."""
    cur = _patch_running(monkeypatch)
    audit = InMemoryAudit()
    mcp, _ = build_server(core_config(trino_http_scheme="http"), audit=audit)

    async def scenario():
        with anyio.move_on_after(0.3):
            await mcp.call_tool("list_catalogs", {})

    anyio.run(scenario)
    assert cur.fetching.is_set() and cur.cancelled.wait(2)
    assert [(e.tool, e.error) for e in audit.events] == [("list_catalogs", CANCELLED)]


def test_a_query_of_a_cancelled_call_never_starts(monkeypatch):
    seen = []
    monkeypatch.setattr(tc.trino.dbapi, "connect", lambda **kw: seen.append(kw))
    client = tc.TrinoClient(core_config(trino_http_scheme="http"))
    gate = CallGate(1)

    def reads() -> str:
        cancel_call(current_call())  # the client left before the query
        client.query("SELECT 1")
        return "{}"  # pragma: no cover

    with pytest.raises(tc.QueryCancelled):
        asyncio.run(audited(None, reads, gate=gate)())
    assert seen == []


def test_cancel_all_cancels_the_queries_of_every_call_in_flight():
    """The one function a server that stops uses: every call in flight, none after."""
    gate = CallGate(3)
    release = threading.Event()
    calls = []

    def stuck() -> str:
        calls.append(current_call())
        release.wait(10)
        return "{}"

    async def scenario():
        tasks = [asyncio.ensure_future(audited(None, stuck, gate=gate)()) for _ in range(2)]
        await asyncio.to_thread(_until, lambda: len(calls) == 2)
        gate.cancel_all()
        assert all(c.cancellation.is_set() for c in calls)
        release.set()
        await asyncio.gather(*tasks)

    asyncio.run(scenario())
    cancel_call(type("Call", (), {"cancellation": None})())  # a call outside a gate: nothing


def test_cancel_all_waits_for_the_cancels_to_be_sent_within_its_bound():
    """A server that stops returns once the cancels have reached Trino, never later than the
    bound it gives, then the process ends."""
    sent, slow = threading.Event(), threading.Event()
    gate = CallGate(2)
    stops = []

    class _Call:
        def __init__(self, stop):
            self.cancellation = tc.Cancellation()
            self.cancellation.watch(stop)

    def quick():
        sent.set()

    gate._active.update(
        {1: _Call(quick), 2: _Call(lambda: slow.wait(10)), 3: _Call(lambda: stops.append(1))}
    )
    gate._active[4] = type("Bare", (), {"cancellation": None})()  # not started: nothing to wait
    started = time.monotonic()
    gate.cancel_all(wait=0.3)
    assert sent.is_set() and 0.25 <= time.monotonic() - started < 2
    slow.set()


# ---- rate limits per caller and per client application


def test_a_token_bucket_lets_a_burst_through_then_the_rate():
    now = [0.0]
    buckets = TokenBuckets(60, 2, clock=lambda: now[0])
    for _ in range(2):
        assert buckets.wait("alice") == 0
        buckets.take("alice")
    assert buckets.wait("alice") == pytest.approx(1.0)
    assert buckets.wait("bob") == 0, "each key has its own bucket"
    now[0] += 0.5
    assert buckets.wait("alice") == pytest.approx(0.5)
    now[0] += 0.5
    assert buckets.wait("alice") == 0
    now[0] += PRUNE_SECONDS
    buckets.wait("carol")  # a bucket back to full is forgotten
    assert len(buckets) == 0
    assert not TokenBuckets(0, 1).enabled and TokenBuckets(1, 1).enabled


def _limited(**settings):
    now = [0.0]
    audit, metrics = InMemoryAudit(), Metrics()
    gate = CallGate(4, metrics=metrics, clock=lambda: now[0], **settings)
    return gate, audit, metrics, now


def test_a_caller_past_its_rate_is_refused_with_the_time_to_wait():
    """The MCP specification (2026-07-28, Tools, security) asks a server to rate limit tool
    calls; one caller in a loop is refused, others are not."""
    gate, audit, metrics, now = _limited(caller_per_minute=60, caller_burst=2)
    tool = audited(audit, lambda: "{}", name="list_catalogs", gate=gate)
    outs = [asyncio.run(_as("alice", tool, client_id="desk")) for _ in range(3)]
    assert outs[:2] == ["{}", "{}"]
    assert _payload(outs[2]) == {
        "error": "too many calls: this server's rate limit for you or your application is reached",
        "kind": "rate_limited",
        "hint": "Call again in 1 s, and make fewer calls.",
        "retry_after_seconds": 1,
    }
    assert asyncio.run(_as("bob", tool)) == "{}", "another caller has its own bucket"
    now[0] += 1
    assert asyncio.run(_as("alice", tool)) == "{}"
    refused = [e for e in audit.events if isinstance(e, RefusalEvent)]
    assert [(e.reason, e.subject, e.client_id, e.tool, e.status) for e in refused] == [
        ("rate_limited", "alice", "desk", "list_catalogs", 0)
    ]
    assert _value(metrics, "mcp_trino_request_refusals_total", reason="rate_limited") == 1


def test_an_application_past_its_rate_is_refused_whoever_calls():
    gate, audit, _, _ = _limited(client_per_minute=60, client_burst=1)
    tool = audited(audit, lambda: "{}", gate=gate)
    assert asyncio.run(_as("alice", tool, client_id="agent")) == "{}"
    assert _payload(asyncio.run(_as("bob", tool, client_id="agent")))["kind"] == "rate_limited"
    assert asyncio.run(_as("bob", tool, client_id="desk")) == "{}"
    assert asyncio.run(_as("carol", tool)) == "{}", "no client id, no client limit"


def test_a_refused_call_takes_nothing_from_the_buckets():
    gate, _, _, _ = _limited(caller_per_minute=60, caller_burst=2, client_per_minute=60)
    gate._max = 0  # every call is busy: none may count against the rate
    tool = audited(None, lambda: "{}", gate=gate)
    for _ in range(3):
        assert _payload(asyncio.run(_as("alice", tool, client_id="x")))["kind"] == "busy"
    gate._max = 4
    assert asyncio.run(_as("alice", tool, client_id="x")) == "{}", "the buckets are still full"
    # the client's bucket (burst 1) is now empty: the next call is refused by it, and takes
    # nothing from the caller's bucket either, which still holds one call of its two
    assert _payload(asyncio.run(_as("alice", tool, client_id="x")))["kind"] == "rate_limited"
    assert gate._callers.wait("alice") == 0


def test_without_a_verified_caller_the_service_user_is_the_caller():
    service = CallGate.from_config(
        core_config(trino_identity_mode="service", trino_user="svc", rate_limit_caller_burst=1)
    )
    assert service._fallback == "svc"
    tool = audited(None, lambda: "{}", gate=service)
    assert asyncio.run(tool()) == "{}"
    assert _payload(asyncio.run(tool()))["kind"] == "rate_limited", "every call runs as svc"
    jwt = CallGate.from_config(core_config(trino_identity_mode="jwt"))
    assert jwt._fallback == ""


def test_on_the_real_sdk_a_rate_limited_call_is_a_tool_error_the_agent_reads(monkeypatch):
    monkeypatch.setattr(
        tc.TrinoClient,
        "query",
        lambda self, sql, user=None, **kw: {
            "columns": ["c"],
            "rows": [["c"]],
            "row_count": 1,
            "truncated": False,
        },
    )
    mcp, _ = build_server(core_config(rate_limit_caller_burst=1))

    async def scenario():
        first = await mcp.call_tool("list_catalogs", {})
        second = await mcp.call_tool("list_catalogs", {})
        return first, second

    first, second = anyio.run(scenario)
    assert first.is_error is False
    assert _payload(second)["kind"] == "rate_limited" and second.structured_content is None


def test_a_refusal_answers_the_tools_error_shape():
    out = Refusal("busy", "full", "later").result()
    assert out.is_error and json.loads(out.content[0].text) == {
        "error": "full",
        "kind": "busy",
        "hint": "later",
    }


# ---- the settings


def test_the_execution_settings_and_their_defaults(monkeypatch):
    for name in (
        "MCP_MAX_CONCURRENT_CALLS",
        "MCP_MAX_CONCURRENT_CALLS_PER_CALLER",
        "MCP_READY_TIMEOUT_SECONDS",
        "MCP_READY_CACHE_SECONDS",
        "MCP_RATE_LIMIT_CALLER_PER_MINUTE",
        "MCP_RATE_LIMIT_CALLER_BURST",
        "MCP_RATE_LIMIT_CLIENT_PER_MINUTE",
        "MCP_RATE_LIMIT_CLIENT_BURST",
    ):
        monkeypatch.delenv(name, raising=False)
    cfg = Config.from_env()
    assert (cfg.max_concurrent_calls, cfg.ready_timeout_seconds, cfg.ready_cache_seconds) == (
        DEFAULT_MAX_CONCURRENT_CALLS,
        DEFAULT_READY_TIMEOUT_SECONDS,
        DEFAULT_READY_CACHE_SECONDS,
    )
    assert (cfg.rate_limit_caller_per_minute, cfg.rate_limit_caller_burst) == (
        DEFAULT_RATE_LIMIT_CALLER_PER_MINUTE,
        DEFAULT_RATE_LIMIT_CALLER_BURST,
    )
    assert cfg.rate_limit_client_per_minute == DEFAULT_RATE_LIMIT_CLIENT_PER_MINUTE == 0
    assert cfg.max_concurrent_calls_per_caller == DEFAULT_MAX_CONCURRENT_CALLS_PER_CALLER == 4
    monkeypatch.setenv("MCP_MAX_CONCURRENT_CALLS", "8")
    monkeypatch.setenv("MCP_MAX_CONCURRENT_CALLS_PER_CALLER", "2")
    monkeypatch.setenv("MCP_READY_TIMEOUT_SECONDS", "1.5")
    monkeypatch.setenv("MCP_READY_CACHE_SECONDS", "0")
    monkeypatch.setenv("MCP_RATE_LIMIT_CALLER_PER_MINUTE", "0")
    monkeypatch.setenv("MCP_RATE_LIMIT_CALLER_BURST", "5")
    monkeypatch.setenv("MCP_RATE_LIMIT_CLIENT_PER_MINUTE", "120")
    monkeypatch.setenv("MCP_RATE_LIMIT_CLIENT_BURST", "30")
    cfg = Config.from_env()
    assert cfg.max_concurrent_calls_per_caller == 2
    assert (cfg.max_concurrent_calls, cfg.ready_timeout_seconds, cfg.ready_cache_seconds) == (
        8,
        1.5,
        0.0,
    )
    assert (
        cfg.rate_limit_caller_per_minute,
        cfg.rate_limit_caller_burst,
        cfg.rate_limit_client_per_minute,
        cfg.rate_limit_client_burst,
    ) == (0, 5, 120, 30)


@pytest.mark.parametrize(
    ("over", "problem"),
    [
        ({"max_concurrent_calls": 0}, "MCP_MAX_CONCURRENT_CALLS=0"),
        ({"max_concurrent_calls": 1025}, "MCP_MAX_CONCURRENT_CALLS=1025"),
        ({"max_concurrent_calls_per_caller": -1}, "MCP_MAX_CONCURRENT_CALLS_PER_CALLER=-1"),
        ({"max_concurrent_calls_per_caller": 1025}, "MCP_MAX_CONCURRENT_CALLS_PER_CALLER=1025"),
        ({"ready_timeout_seconds": 0.0}, "MCP_READY_TIMEOUT_SECONDS=0"),
        ({"ready_timeout_seconds": float("nan")}, "MCP_READY_TIMEOUT_SECONDS=nan"),
        ({"ready_cache_seconds": -1.0}, "MCP_READY_CACHE_SECONDS=-1"),
        ({"rate_limit_caller_per_minute": -1}, "MCP_RATE_LIMIT_CALLER_PER_MINUTE=-1"),
        ({"rate_limit_caller_burst": 0}, "MCP_RATE_LIMIT_CALLER_BURST=0"),
        ({"rate_limit_client_burst": 10**7}, "MCP_RATE_LIMIT_CLIENT_BURST=10000000"),
    ],
)
def test_an_execution_setting_out_of_its_bounds_refuses_to_start(over, problem):
    assert any(p.startswith(problem) for p in core_config(**over).problems())


def test_a_ready_trino_is_asked_once_a_minute_and_a_failed_one_again_soon():
    now, failing, asked = [0.0], [False], []

    class _Trino:
        def ping(self, timeout):
            asked.append(now[0])
            if failing[0]:
                raise OSError("down")

    def probe(cache, keep):
        return ReadinessProbe(_Trino(), 1, cache, clock=lambda: now[0], keep_seconds=keep)

    async def every_second(one, seconds):
        for _ in range(seconds):
            await one.check()
            now[0] += 1

    asyncio.run(every_second(probe(5, 60), 120))
    assert asked == [0, 60]
    failing[0] = True
    asked.clear()
    asyncio.run(every_second(probe(5, 60), 15))
    assert asked == [120, 125, 130], "a Trino that comes back is seen within the short time"
    failing[0] = False
    asked.clear()
    asyncio.run(every_second(probe(0, 60), 3))
    assert len(asked) == 3, "0 keeps nothing"


def test_the_queries_of_the_probe_carry_their_own_tag(monkeypatch):
    import akko_mcp_trino.trino_client as tc
    from tests.tool_doubles import core_config

    seen = []

    def connect(**settings):
        seen.append(settings["client_tags"])
        raise OSError("no Trino here")

    monkeypatch.setattr(tc.trino.dbapi, "connect", connect)
    with pytest.raises(OSError):
        tc.TrinoClient(core_config()).ping(1)
    assert seen == [["mcp-ready"]]
    assert any("MCP_READY_KEEP" in p for p in core_config(ready_keep_seconds=-1).problems())
