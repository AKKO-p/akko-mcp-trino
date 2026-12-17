"""Running a tool call: admitted, bounded, on time, and stopped when nobody waits for it.

Every tool call, a plugin's included, goes through one `CallGate`, in this order:

* **The rate limits** (``MCP_RATE_LIMIT_*``): a token bucket for each caller and one for each
  client application, kept in this process's memory. The caller is the verified subject; a
  call without one counts against ``TRINO_USER`` in the ``service`` mode (every such call runs
  as that user), against one shared bucket otherwise. The client is the verified ``client_id``
  of the token; a call without one has no client limit. A call past either limit is refused
  ``rate_limited``, with the seconds until one more call passes. Each replica keeps its own
  buckets: with N replicas a caller may make up to N times the rate, and a limit for the whole
  service belongs to the gateway in front of it.
* **A slot**: at most ``MCP_MAX_CONCURRENT_CALLS`` calls run at once in the process. Past them a
  call is refused ``busy`` at once, never queued. A synchronous tool runs in a thread of the
  gate's own pool, sized to that bound, so that a slot always finds its thread, and the threads
  the SDK and the verification of tokens share are never taken by tools. One caller (the same as
  for the rate limits) holds at most ``MCP_MAX_CONCURRENT_CALLS_PER_CALLER`` of them (4 by
  default, 0 for no such limit), and the others stay free for everyone else: past it the agent
  reads ``busy`` too, and the audit says ``caller_busy``. Like the buckets, the slots are counted
  in each process: with N replicas a caller may run up to N times as many calls at once.
* **The call's budget** (``MCP_CALL_TIMEOUT_SECONDS``) counts from the call's arrival. Past its
  deadline, and a grace (``GRACE_SECONDS``) for the tool to answer its own error, the call
  answers its ``time_budget`` error, whatever its thread still waits on, and the Trino queries
  of the call are cancelled. The thread keeps its slot until it ends: the bound counts the
  threads that really run.
* **The client leaving**: when the client stops waiting (the HTTP request closed, or a
  ``notifications/cancelled``), the SDK cancels the call, and its Trino queries are cancelled
  at once, never left to run until their budget.

`cancel_call` is the one way to stop the Trino queries of a call; `CallGate.cancel_all` stops
those of every call in flight, for a server that stops.

A refusal answers an MCP tool error (``isError: true``, made by
`akko_mcp_trino.errors.tool_error`, like every error of a tool) whose text is the JSON every
error of the tools has, ``{"error", "kind", "hint", "retry_after_seconds"}``: the seconds until
a rate limit lets one more call pass, `BUSY_RETRY_SECONDS` for a call refused ``busy``. The
tool layer writes its audit line (``event: refused``); the gate counts it in
``mcp_trino_request_refusals_total`` by its reason, ``busy``, ``caller_busy`` or
``rate_limited``.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Optional

from mcp.types import CallToolResult

from .audit import ToolCall
from .config import DEFAULT_MAX_CONCURRENT_CALLS, Config
from .errors import (
    AUDIT_UNAVAILABLE,
    BUSY,
    BUSY_RETRY_SECONDS,
    RATE_LIMITED,
    RETRY_AFTER,
    tool_error,
)
from .log_writer import AuditGuard
from .trino_client import Cancellation

# Past a call's deadline, the time its tool has left to answer its own time_budget error (with
# the ids of the queries it cancelled) before the gate answers it in its place.
GRACE_SECONDS = 0.5
# The reason, in the audit and in the metric, of a call past its caller's share of the slots.
CALLER_BUSY = "caller_busy"
# How often the buckets come back to full are forgotten: a full bucket is one never used.
PRUNE_SECONDS = 60.0


@dataclass(frozen=True)
class Refusal:
    """A call refused before its tool ran: ``reason`` (``busy``, ``caller_busy``,
    ``rate_limited``, ``audit_unavailable``), what the agent reads, the seconds until a call
    may pass (a rate limit) or should be tried again (busy), and the ``kind`` of the error when
    it is not the reason."""

    reason: str
    message: str
    hint: str
    retry_after: float = 0.0
    kind: str = ""

    def result(self) -> CallToolResult:
        """The MCP tool error the agent receives: ``isError``, and the JSON of the tools'
        errors as its text."""
        body: dict[str, Any] = {
            "error": self.message,
            "kind": self.kind or self.reason,
            "hint": self.hint,
        }
        if self.retry_after > 0:
            body[RETRY_AFTER] = math.ceil(self.retry_after)
        return tool_error(json.dumps(body, separators=(",", ":")))


# A call refused, or whose answer is withheld, with MCP_AUDIT_REQUIRED=true.
UNAUDITED = Refusal(
    AUDIT_UNAVAILABLE,
    "this server cannot write its audit, and serves no data without it",
    "Try again later, and tell the server's operator: its log output is not being read.",
)


class _Late:
    """What `CallGate.run` returns for a call its tool did not answer within its budget."""


LATE = _Late()


class TokenBuckets:
    """A token bucket for each key, in memory: ``burst`` calls at once, refilled at
    ``per_minute`` calls a minute; ``per_minute`` 0 limits nothing. A bucket back to full is
    forgotten (at most once every `PRUNE_SECONDS`), so that the memory follows the keys seen
    lately, never every key seen. Not locked: the gate holds its lock around every use."""

    def __init__(
        self, per_minute: int, burst: int, clock: Callable[[], float] = time.monotonic
    ) -> None:
        """Keep the rate and the burst; no bucket yet."""
        self._rate = per_minute / 60.0
        self._burst = float(max(1, burst))
        self._clock = clock
        self._buckets: dict[str, tuple[float, float]] = {}  # key: (tokens, when counted)
        self._pruned = clock()

    @property
    def enabled(self) -> bool:
        """Whether this limit limits anything."""
        return self._rate > 0

    def __len__(self) -> int:
        """The buckets kept."""
        return len(self._buckets)

    def _tokens(self, key: str, now: float) -> float:
        tokens, when = self._buckets.get(key, (self._burst, now))
        return min(self._burst, tokens + (now - when) * self._rate)

    def wait(self, key: str) -> float:
        """0 when ``key`` may make a call now, else the seconds until it may."""
        now = self._clock()
        self._prune(now)
        tokens = self._tokens(key, now)
        return 0.0 if tokens >= 1 else (1 - tokens) / self._rate

    def take(self, key: str) -> None:
        """Count one call of ``key`` (after ``wait`` said it may)."""
        now = self._clock()
        self._buckets[key] = (self._tokens(key, now) - 1, now)

    def _prune(self, now: float) -> None:
        if now - self._pruned < PRUNE_SECONDS:
            return
        self._pruned = now
        full = [key for key in self._buckets if self._tokens(key, now) >= self._burst]
        for key in full:
            del self._buckets[key]


def cancel_call(call: ToolCall) -> None:
    """Cancel in Trino every query of ``call`` running now, and refuse every later one,
    without waiting: the call's answer will reach nobody, or past its budget."""
    cancellation = call.cancellation
    if cancellation is not None:
        cancellation.cancel()


class CallGate:
    """The rate limits, the bound on the calls at once, the budget and the cancellation of
    every tool call of one process (see the module's docstring)."""

    def __init__(
        self,
        max_concurrent: int = DEFAULT_MAX_CONCURRENT_CALLS,
        *,
        max_per_caller: int = 0,
        caller_per_minute: int = 0,
        caller_burst: int = 1,
        client_per_minute: int = 0,
        client_burst: int = 1,
        fallback_caller: str = "",
        metrics: Any = None,
        clock: Callable[[], float] = time.monotonic,
        grace_seconds: float = GRACE_SECONDS,
        guard: Optional[AuditGuard] = None,
    ) -> None:
        """``max_concurrent`` calls at once, ``max_per_caller`` of them for one caller (0: no
        limit of its own); the caller's and the client's rate limits;
        ``fallback_caller``, the bucket of a call without a verified caller (``TRINO_USER``
        in the ``service`` mode); ``metrics`` count the refusals and the calls in flight;
        ``guard``, when given, refuses every call while the audit cannot be written."""
        self.guard = guard
        self._max = max_concurrent
        self._max_per_caller = max_per_caller
        self._callers = TokenBuckets(caller_per_minute, caller_burst, clock)
        self._clients = TokenBuckets(client_per_minute, client_burst, clock)
        self._fallback = fallback_caller
        self._metrics = metrics
        self._grace = grace_seconds
        self._lock = threading.Lock()
        self._running = 0
        self._running_by: dict[str, int] = {}  # caller: its calls running now, never 0
        self._active: dict[int, ToolCall] = {}
        # Threads are started on demand, never more than the calls admitted at once.
        self._threads = ThreadPoolExecutor(
            max_workers=max_concurrent, thread_name_prefix="mcp-tool"
        )

    @classmethod
    def from_config(
        cls, config: Config, metrics: Any = None, guard: Optional[AuditGuard] = None
    ) -> "CallGate":
        """The gate ``config`` sets: ``MCP_MAX_CONCURRENT_CALLS``,
        ``MCP_MAX_CONCURRENT_CALLS_PER_CALLER`` and ``MCP_RATE_LIMIT_*``;
        ``guard`` for ``MCP_AUDIT_REQUIRED``."""
        return cls(
            config.max_concurrent_calls,
            max_per_caller=config.max_concurrent_calls_per_caller,
            caller_per_minute=config.rate_limit_caller_per_minute,
            caller_burst=config.rate_limit_caller_burst,
            client_per_minute=config.rate_limit_client_per_minute,
            client_burst=config.rate_limit_client_burst,
            fallback_caller=config.trino_user if config.trino_identity_mode == "service" else "",
            metrics=metrics,
            guard=guard,
        )

    async def unaudited(self, mark: int) -> Optional[Refusal]:
        """The refusal that replaces an answer whose audit line is not written; None when it
        is, or when no guard asks for it."""
        if self.guard is None or await self.guard.confirmed(mark):
            return None
        self._refused(UNAUDITED)
        return UNAUDITED

    def _refused(self, refusal: Refusal) -> None:
        if self._metrics is not None:
            self._metrics.refusals.labels(reason=refusal.reason).inc()

    @property
    def running(self) -> int:
        """The calls running now, threads that outlived their answer included."""
        return self._running

    def _caller(self, principal: Any) -> str:
        """Whom a call counts for: the verified subject, else the configured fallback."""
        return getattr(principal, "subject", "") or self._fallback

    def _admit(self, principal: Any) -> Optional[Refusal]:
        """Take a slot and a call from each bucket, or say why not, taking nothing."""
        if self.guard is not None and self.guard.blocked():
            return UNAUDITED
        caller = self._caller(principal)
        client = getattr(principal, "client_id", "") or ""
        with self._lock:
            wait = self._callers.wait(caller) if self._callers.enabled else 0.0
            if client and self._clients.enabled:
                wait = max(wait, self._clients.wait(client))
            if wait > 0:
                return Refusal(
                    RATE_LIMITED,
                    "too many calls: this server's rate limit for you or your application "
                    "is reached",
                    f"Call again in {math.ceil(wait)} s, and make fewer calls.",
                    wait,
                )
            if self._running >= self._max:
                return Refusal(
                    BUSY,
                    f"{self._max} tool calls already run on this server",
                    f"Call again in {BUSY_RETRY_SECONDS} s or more.",
                    BUSY_RETRY_SECONDS,
                )
            mine = self._running_by.get(caller, 0)
            if 0 < self._max_per_caller <= mine:
                return Refusal(
                    CALLER_BUSY,
                    f"{mine} of your tool calls already run on this server, the most one "
                    "caller may run at once",
                    "Wait for one of them to end, then call again "
                    f"(in {BUSY_RETRY_SECONDS} s or more).",
                    BUSY_RETRY_SECONDS,
                    kind=BUSY,
                )
            if self._callers.enabled:
                self._callers.take(caller)
            if client and self._clients.enabled:
                self._clients.take(client)
            self._running += 1
            self._running_by[caller] = mine + 1
        self._in_flight()
        return None

    def _in_flight(self) -> None:
        if self._metrics is not None:
            self._metrics.calls_in_flight.set(self._running)

    def _release(self, call: ToolCall, caller: str) -> None:
        """Free the slot of ``call`` of ``caller``: its thread or its task has ended."""
        with self._lock:
            self._running -= 1
            self._running_by[caller] -= 1
            if not self._running_by[caller]:
                del self._running_by[caller]
            self._active.pop(id(call), None)
        self._in_flight()

    def cancel_all(self, wait: float = 0.0) -> None:
        """Cancel the Trino queries of every call in flight (see `cancel_call`). With
        ``wait`` above 0, return once their cancels are sent to Trino, or ``wait`` seconds in
        all have passed: a server that stops cancels before the process ends."""
        with self._lock:
            calls = list(self._active.values())
        for call in calls:
            cancel_call(call)
        if wait <= 0:
            return
        end = time.monotonic() + wait
        for call in calls:
            if call.cancellation is not None:
                call.cancellation.wait(max(0.0, end - time.monotonic()))

    async def run(
        self, call: ToolCall, principal: Any, body: Callable[[], Any], is_async: bool
    ) -> Any:
        """Run ``body`` for ``call``: a `Refusal` when it may not run now, `LATE` when it
        did not answer within the call's budget and grace, what it returned otherwise.

        ``body`` is a coroutine function when ``is_async``, run as a task in this event
        loop, else a function run in a thread of the gate; either way in a copy of the
        current context, where ``call`` is bound. A cancellation of the awaiting task (the
        client left) cancels the call's queries and goes on."""
        refusal = self._admit(principal)
        if refusal is not None:
            self._refused(refusal)
            return refusal
        caller = self._caller(principal)
        call.cancellation = Cancellation()
        context = contextvars.copy_context()
        with self._lock:
            self._active[id(call)] = call
        future: asyncio.Future[Any]
        try:
            loop = asyncio.get_running_loop()
            if is_async:
                future = loop.create_task(body(), context=context)
                future.add_done_callback(lambda _: self._release(call, caller))
            else:
                # The thread frees its slot as it ends, whether or not anyone still awaits it.
                def in_thread() -> Any:
                    try:
                        return context.run(body)
                    finally:
                        self._release(call, caller)

                future = loop.run_in_executor(self._threads, in_thread)
        except BaseException:
            self._release(call, caller)
            raise
        future.add_done_callback(_retrieved)
        left = call.time_left()
        timeout = None if left is None else max(0.0, left) + self._grace
        try:
            finished, _ = await asyncio.wait({future}, timeout=timeout)
        except asyncio.CancelledError:
            self._stop(call, future, is_async)
            raise
        if future in finished:
            return future.result()
        call.timed_out()
        self._stop(call, future, is_async)
        return LATE

    @staticmethod
    def _stop(call: ToolCall, future: "asyncio.Future[Any]", is_async: bool) -> None:
        """Cancel the queries of ``call``, and its task. Never the future of a thread: it would
        end at once, and free the slot of a thread that still runs until its queries stop."""
        cancel_call(call)
        if is_async:
            future.cancel()


def _retrieved(future: "asyncio.Future[Any]") -> None:
    """Retrieve what a call's thread or task raised, so that a failure past its answer is not
    logged as an error nobody handled."""
    if not future.cancelled():
        future.exception()


_default: Optional[CallGate] = None
_default_lock = threading.Lock()


def default_gate() -> CallGate:
    """The process's gate for tools wrapped without one: the default bound, no rate limit."""
    global _default
    with _default_lock:
        if _default is None:
            _default = CallGate()
        return _default
