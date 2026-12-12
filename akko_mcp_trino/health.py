"""Kubernetes health endpoints: /health (process liveness) and /ready (Trino reachable).

/health says whether the server still serves: it answers on a port and an event loop of its
own, so it watches the loop the tools are served by (`LoopWatch`), which beats every second,
and answers 503 once that loop has not beaten for ``STALL_SECONDS``. Kubernetes then restarts
a pod that would otherwise stay up and answer nobody.

/health deliberately does NOT probe Trino: a liveness check that depends on a
downstream would restart every pod the moment Trino hiccups, turning a partial
outage into a total one. /ready checks Trino the way the identity mode can (a bounded
`SELECT 1` in the core's `service` mode). /metrics is exposed when a metrics registry is supplied.

Nothing /ready does blocks the event loop /health answers on: the probe of Trino runs in a
thread of its own (`ReadinessProbe`), one at a time, waited for ``MCP_READY_TIMEOUT_SECONDS``
at most (its queries and requests are bounded by the same time); past it, /ready answers
``trino_timeout`` while the probe ends on its own. A failure is kept
``MCP_READY_CACHE_SECONDS`` and a success ``MCP_READY_KEEP_SECONDS``, so that a Trino that
answers receives one probe a minute and one that comes back is seen at once. A Trino that accepts
connections and never answers makes the pod not ready, never restarted.

The health port answers anyone who reaches it, without a token: a failed /ready says why
in a short code (``readiness_code``), never the exception, whose text names the address of
Trino and what its driver said. The exception goes to the server's log, once each time the
reason changes, and back to ready. The probe's queries stay out of the query metrics; the
probes have their own counter, by result (``mcp_trino_ready_checks_total``).
"""

from __future__ import annotations

import asyncio
import logging
import re
import ssl
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable, Iterator, Optional

import httpx
import trino.exceptions
import urllib3.exceptions
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .config import (
    DEFAULT_READY_CACHE_SECONDS,
    DEFAULT_READY_KEEP_SECONDS,
    DEFAULT_READY_TIMEOUT_SECONDS,
)
from .trino_client import TrinoClient, TrinoNotReady

log = logging.getLogger(__name__)

READY = "ready"
# How long the event loop of the tools may go without a beat before /health answers 503.
STALL_SECONDS = 30.0
AUDIT_UNAVAILABLE = "audit_unavailable"
# Every code a failed /ready may answer, and the label of the probes' counter.
READINESS_CODES = (
    "trino_starting",
    "trino_unavailable",
    "trino_auth_failed",
    "trino_permission_denied",
    "trino_query_failed",
    "trino_http_error",
    "trino_tls_failed",
    "trino_timeout",
    "trino_unreachable",
    "identity_refused",
    "trino_error",
    AUDIT_UNAVAILABLE,
)
_HTTP_STATUS = re.compile(r"error (\d{3})")
_DENIED = frozenset({"PERMISSION_DENIED", "ACCESS_DENIED"})


def _chain(exc: BaseException) -> Iterator[BaseException]:
    """``exc`` and the exceptions it was raised from or during, at most ten deep."""
    seen: BaseException | None = exc
    for _ in range(10):
        if seen is None:
            return
        yield seen
        seen = seen.__cause__ or seen.__context__


def readiness_code(exc: BaseException) -> str:
    """Why Trino is not ready, in one of ``READINESS_CODES``: what Trino answered when it
    answered, else what kept the probe from reaching it (TLS, a timeout, the network)."""
    if isinstance(exc, TrinoNotReady) and exc.code in READINESS_CODES:
        return exc.code
    if isinstance(exc, PermissionError):
        return "identity_refused"
    if isinstance(exc, trino.exceptions.TrinoAuthError):
        return "trino_auth_failed"
    if isinstance(exc, trino.exceptions.HttpError):
        found = _HTTP_STATUS.match(str(exc))
        status = int(found.group(1)) if found else 0
        if status == 401:
            return "trino_auth_failed"
        if status == 403:
            return "trino_permission_denied"
        if status in (502, 503, 504):
            return "trino_unavailable"
        return "trino_http_error"
    if isinstance(exc, trino.exceptions.TrinoQueryError):
        return "trino_permission_denied" if exc.error_name in _DENIED else "trino_query_failed"
    chain = list(_chain(exc))
    if any(isinstance(e, (ssl.SSLError, urllib3.exceptions.SSLError)) for e in chain):
        return "trino_tls_failed"
    # urllib3 derives a failed connection (a name that does not resolve, a refusal) from its
    # connect timeout: it is no timeout.
    if any(isinstance(e, urllib3.exceptions.NewConnectionError) for e in chain):
        return "trino_unreachable"
    if any(
        isinstance(e, (TimeoutError, urllib3.exceptions.TimeoutError, httpx.TimeoutException))
        for e in chain
    ):
        return "trino_timeout"
    if any(
        isinstance(
            e,
            (
                trino.exceptions.TrinoConnectionError,
                urllib3.exceptions.HTTPError,
                httpx.TransportError,
                OSError,
            ),
        )
        for e in chain
    ):
        return "trino_unreachable"
    return "trino_error"


class LoopWatch:
    """Whether the event loop that serves the tools still runs. It beats once a second from its
    start to its end; before the one and after the other, nothing is asked of it."""

    def __init__(
        self, stall_seconds: float = STALL_SECONDS, clock: Callable[[], float] = time.monotonic
    ) -> None:
        """No beat yet; the loop is stalled ``stall_seconds`` after its last one."""
        self._stall, self._clock = stall_seconds, clock
        self._last: Optional[float] = None

    def beat(self) -> None:
        """The loop runs now."""
        self._last = self._clock()

    def end(self) -> None:
        """The loop stops serving: nothing more is expected of it."""
        self._last = None

    def stalled(self) -> bool:
        """Whether the loop has not beaten for too long."""
        last = self._last
        return last is not None and self._clock() - last > self._stall


class ReadinessProbe:
    """Whether Trino is ready, asked out of the event loop: one probe at a time in a thread of
    its own (``TrinoClient.ping``, bounded by ``timeout``), waited for ``timeout`` seconds at
    most, a failure kept ``cache_seconds`` and a success ``keep_seconds`` (never less; nothing
    is kept when ``cache_seconds`` is 0). A query Trino has answered since (``answered_at`` of
    the client) is as good a proof as a probe: a server in use sends none. A probe still running
    past ``timeout`` answers ``trino_timeout``, and no other starts until it ends: a Trino that
    never answers holds one thread, never more."""

    def __init__(
        self,
        client: TrinoClient,
        timeout: float = DEFAULT_READY_TIMEOUT_SECONDS,
        cache_seconds: float = DEFAULT_READY_CACHE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        keep_seconds: float = 0.0,
    ) -> None:
        """Keep the client and the bounds; nothing probes Trino before ``check``."""
        self._client, self._timeout = client, timeout
        self._cache, self._clock = cache_seconds, clock
        self._keep = max(cache_seconds, keep_seconds) if cache_seconds > 0 else 0.0
        self._thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mcp-ready")
        # Reentrant: a probe that ended before its callback is added runs it here, at once.
        self._lock = threading.RLock()
        self._pending: Optional[Future] = None
        self._last: Optional[tuple[float, str, Optional[BaseException]]] = None

    def _probe(self) -> tuple[str, Optional[BaseException]]:
        try:
            self._client.ping(self._timeout)
        except Exception as exc:  # noqa: BLE001 - any failure is a reason not to be ready
            return readiness_code(exc), exc
        return READY, None

    def _ended(self, done: Future) -> None:
        code, exc = done.result()  # _probe raises nothing
        with self._lock:
            self._last = (self._clock(), code, exc)
            self._pending = None

    async def check(self) -> tuple[str, Optional[BaseException]]:
        """``ready``, or the code of the reason Trino is not, with the exception behind it."""
        with self._lock:
            last = self._last
            answered = getattr(self._client, "answered_at", None)
            if answered is not None and (last is None or answered > last[0]):
                last = (answered, READY, None)
            if last is not None:
                kept = self._keep if last[1] == READY else self._cache
                if self._clock() - last[0] < kept:
                    return last[1], last[2]
            pending = self._pending
            if pending is None:
                pending = self._pending = self._thread.submit(self._probe)
                pending.add_done_callback(self._ended)
        if pending.done():
            return pending.result()
        try:
            return await asyncio.wait_for(
                asyncio.shield(asyncio.wrap_future(pending)), self._timeout
            )
        except asyncio.TimeoutError:
            late = TimeoutError(f"Trino did not answer within {self._timeout:g} s")
            with self._lock:
                self._last = (self._clock(), "trino_timeout", late)
            return "trino_timeout", late


def build_health_app(
    client: TrinoClient,
    metrics: Any = None,
    *,
    timeout: float = DEFAULT_READY_TIMEOUT_SECONDS,
    cache_seconds: float = DEFAULT_READY_CACHE_SECONDS,
    watch: Optional[LoopWatch] = None,
    audit_blocked: Optional[Callable[[], bool]] = None,
    keep_seconds: float = DEFAULT_READY_KEEP_SECONDS,
) -> Starlette:
    """The health app: ``/health`` never touches Trino and answers 503 when ``watch`` says the
    loop of the tools is stalled; ``/ready`` answers 503 ``audit_unavailable`` while
    ``audit_blocked`` says so (given with ``MCP_AUDIT_REQUIRED=true`` only); ``/ready`` checks Trino
    (``TrinoClient.ping``, by a `ReadinessProbe` of ``timeout``, ``cache_seconds`` and
    ``keep_seconds``) and answers a code when it is not ready, ``/metrics`` when metrics are given.
    """
    last = [READY]
    probe = ReadinessProbe(client, timeout, cache_seconds, keep_seconds=keep_seconds)

    def observe(result: str, exc: BaseException | None = None) -> None:
        if metrics is not None:
            metrics.ready_checks.labels(result=result).inc()
        if result == last[0]:
            return
        if result == AUDIT_UNAVAILABLE:
            log.error("not ready: the audit cannot be written (MCP_AUDIT_REQUIRED=true)")
        elif exc is not None:
            log.warning("not ready: %s (%s: %s)", result, type(exc).__name__, exc)
        else:
            log.info("ready again after %s", last[0])
        last[0] = result

    async def health(_request):
        if watch is not None and watch.stalled():
            return JSONResponse({"status": "error", "reason": "stalled"}, status_code=503)
        return JSONResponse({"status": "ok"})

    async def ready(_request):
        if audit_blocked is not None and audit_blocked():
            code, exc = AUDIT_UNAVAILABLE, None
        else:
            code, exc = await probe.check()
        observe(code, exc)
        if code != READY:
            return JSONResponse({"status": "error", "reason": code}, status_code=503)
        return JSONResponse({"status": READY})

    routes = [Route("/health", health), Route("/ready", ready)]
    if metrics is not None:

        async def metrics_route(_request):
            body, content_type = metrics.render()
            return Response(body, media_type=content_type)

        routes.append(Route("/metrics", metrics_route))

    return Starlette(routes=routes)
