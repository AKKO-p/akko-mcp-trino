"""A clean stop: no call cut short, no query left running in Trino, no wait for a client at rest.

Kubernetes stops a pod with SIGTERM, removes it from the Service's endpoints at the same
moment, and kills it once the grace period (``terminationGracePeriodSeconds``) is over. The
endpoints take a few seconds to leave every load balancer, and a client keeps the connection
it has. So, over HTTP, on SIGTERM:

1. For ``MCP_SHUTDOWN_DELAY_SECONDS`` the server serves as before, but every answer closes
   its connection (``Connection: close``): each client opens a new one for its next request,
   which the load balancer sends to another replica. No connection is closed under a client
   that is sending a request on it.
2. Then it stops accepting connections, closes the idle ones, ends what carries no call (an
   event stream a client keeps open, a request whose body is not received whole), and gives the
   calls in flight ``MCP_SHUTDOWN_TIMEOUT_SECONDS`` to end (uvicorn's graceful shutdown).
   Over ``sse``, the answers travel on the event streams: they end once no call runs.
3. Past that, the calls still running are stopped and their Trino queries are cancelled in
   Trino (`CallGate.cancel_all`), before the process ends: none is left to run until
   Trino's own limit. The grace period must cover the three: the chart computes it.

A second SIGTERM, or SIGINT (Ctrl+C), stops at once: the calls in flight are cancelled in Trino
and answered with an error, and the process ends as above, or is ended ``FORCE_SECONDS`` later,
whatever it still waits for, its ``server_stop`` line written. uvicorn alone does not do it: its
own forced exit skips the application's shutdown, hence the cancels and that line, and still
waits for the connections to close and for the threads of the tools to end.

Over stdio (`StdioStop`), SIGTERM and SIGINT do the same from the first one: nobody else is
served, and the host that stops the server waits for no answer. Python alone stops on neither
when it should: SIGINT cancels the event loop's tasks, one of which waits for the next line of
stdin in a thread that nothing interrupts.

The streamable HTTP transport answers in Server-Sent Events through sse-starlette, which
replaces uvicorn's signal handler to end every event stream at the first SIGTERM: a call in
flight would lose its answer at once, whatever time it had left. ``serve`` turns that off: the
streams end in step 2, or with their call.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
import threading
import time
from types import FrameType
from typing import Any, Awaitable, Callable, MutableMapping, Optional

import uvicorn
from starlette.responses import PlainTextResponse

from .http_limits import TrackRequests, with_header_timeout

_Message = MutableMapping[str, Any]
_Receive = Callable[[], Awaitable[_Message]]
_Send = Callable[[_Message], Awaitable[None]]

log = logging.getLogger(__name__)

# A stop at once: how long the cancels of the calls in flight may take, and how long after the
# signal the process ends whatever it still waits for.
CANCEL_SECONDS = 2.0
FORCE_SECONDS = 5.0
# Over ``sse``, how long no message must have been handled before the event streams end: the
# last answer leaves on one of them just after its call.
QUIET_SECONDS = 0.5
_POLL_SECONDS = 0.1


class Handling:
    """The messages the MCP SDK handles now, tool calls included: a middleware of the SDK's
    server. Over ``sse``, a call is answered on another request than the one that asked for it;
    over stdio, there is no request at all."""

    def __init__(self) -> None:
        """None yet."""
        self.count = 0

    async def __call__(self, ctx: Any, call_next: Callable[[Any], Awaitable[Any]]) -> Any:
        """Handle one message, counted meanwhile."""
        self.count += 1
        try:
            return await call_next(ctx)
        finally:
            self.count -= 1

    def settle(self, deadline: float) -> None:
        """Wait, in another thread than the event loop's, until no message is handled, or until
        ``deadline`` on the monotonic clock."""
        while self.count and time.monotonic() < deadline:
            time.sleep(0.02)


class Drain:
    """Whether the server is stopping: once ``begin`` is called, every answer closes its
    connection; once ``finish`` is, every request that carries no call ends. ``signalled`` says
    whether a signal asked the server to stop, as opposed to a start that failed."""

    def __init__(self) -> None:
        """A server serving as usual."""
        self._closing = threading.Event()
        self._finished = False
        self._waits: set[asyncio.Timeout] = set()
        self.signalled = False

    def begin(self) -> None:
        """From now on, every answer closes its connection."""
        self._closing.set()

    def closing(self) -> bool:
        """Whether ``begin`` was called."""
        return self._closing.is_set()

    def finish(self) -> None:
        """End every request that waits for its client and carries no call, and those to come.
        Called in the event loop that serves them."""
        if self._finished:
            return
        self._finished = True
        for wait in self._waits:
            wait.reschedule(asyncio.get_running_loop().time())

    async def receive(self, receive: _Receive) -> Optional[_Message]:
        """The next message of ``receive``, or None once ``finish`` is called, which interrupts
        the wait."""
        if self._finished:
            return None
        wait = asyncio.timeout(None)
        try:
            async with wait:
                self._waits.add(wait)
                return await receive()
        except TimeoutError:
            return None
        finally:
            self._waits.discard(wait)


class CloseConnections:
    """ASGI middleware: once the drain has begun, an answer carries ``Connection: close``,
    and the HTTP server closes the connection after it. Checked when the answer starts, so a
    long call that began before the stop closes its connection too.

    Once the drain is finished, a request that carries no call ends (see `_Exchange`)."""

    def __init__(self, app: Any, drain: Drain) -> None:
        """Wrap ``app``; ``drain`` says when the stop began, and when it finished."""
        self._app, self._drain = app, drain

    async def __call__(self, scope: _Message, receive: _Receive, send: _Send) -> None:
        """Serve ``scope``; past the start of the drain, the answer closes its connection."""
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        async def send_closing(message: _Message) -> None:
            if message["type"] == "http.response.start" and self._drain.closing():
                headers = [
                    (name, value)
                    for name, value in message.get("headers", [])
                    if name.lower() != b"connection"
                ]
                message = {**message, "headers": [*headers, (b"connection", b"close")]}
            await send(message)

        await _Exchange(self._drain, scope, receive, send_closing).run(self._app)


class _Exchange:
    """One request, ended by ``drain.finish`` when it carries no call: a ``GET`` (an event
    stream), or a request whose body is not received whole. The application is told that the
    client left, which is how it ends a stream cleanly, and the client receives the end of its
    stream, or 503 when nothing was answered. Any other request has its call to answer, and is
    left to end."""

    def __init__(self, drain: Drain, scope: _Message, receive: _Receive, send: _Send) -> None:
        self._drain, self._scope, self._receive, self._send = drain, scope, receive, send
        self._stream = scope.get("method") == "GET"
        self._whole = self._started = self._completed = self._cut = False

    async def run(self, app: Any) -> None:
        try:
            await app(self._scope, self.receive, self.send)
        except Exception:
            if not self._cut:
                raise
            log.debug("a request ended by the stop of the server raised", exc_info=True)
        if self._completed or not self._cut:
            return
        if self._started:
            await self._send({"type": "http.response.body", "body": b"", "more_body": False})
        else:
            stopping = PlainTextResponse("the server is stopping", status_code=503)
            await stopping(self._scope, self._receive, self._send)

    async def receive(self) -> _Message:
        if self._whole and not self._stream:
            return await self._receive()
        message = await self._drain.receive(self._receive)
        if message is None:
            self._cut = True
            return {"type": "http.disconnect"}
        self._whole = not message.get("more_body", False)
        return message

    async def send(self, message: _Message) -> None:
        if self._cut and self._started:
            return  # past its end, as to a client that left
        if message["type"] == "http.response.start":
            self._started = True
        elif not message.get("more_body", False):
            self._completed = True
        await self._send(message)


class _Server(uvicorn.Server):
    """uvicorn's server, whose first SIGTERM starts the drain and stops ``delay`` seconds
    later, and whose second one, or SIGINT, stops at once: ``force`` then runs in a thread."""

    def __init__(
        self,
        config: uvicorn.Config,
        drain: Drain,
        delay: float,
        force: Optional[Callable[[int], None]] = None,
        handling: Optional[Handling] = None,
    ) -> None:
        super().__init__(config)
        self._drain, self._delay = drain, delay
        self._force, self._handling = force, handling
        self._forced = False

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        # A signal handler: it runs between two bytecodes of the main thread, which may be
        # writing a log line. It sets flags and starts a thread, and never logs: a write to
        # stderr from here, inside one under way, fails and could leave the stop unscheduled.
        self._drain.signalled = True
        if sig != signal.SIGTERM or self._drain.closing():
            self._stop(sig, frame)
            if self._force is not None and not self._forced:
                self._forced = True
                threading.Thread(target=self._force, args=(sig,), daemon=True).start()
            return
        self._drain.begin()
        stop = threading.Thread(target=self._stop_later, args=(sig, frame), daemon=True)
        stop.start()

    def _stop(self, sig: int, frame: FrameType | None) -> None:
        """uvicorn's own stop, asked once: a second SIGINT would make it skip the shutdown of
        the application, which cancels the queries and writes the server_stop line."""
        if not self.should_exit:
            super().handle_exit(sig, frame)

    def _stop_later(self, sig: int, frame: FrameType | None) -> None:
        log.info(
            "SIGTERM: serving %g s more, each answer closing its connection, then stopping",
            self._delay,
        )
        time.sleep(self._delay)
        self._stop(sig, frame)

    async def shutdown(self, sockets: Optional[list[socket.socket]] = None) -> None:
        """uvicorn's graceful shutdown, while what carries no call is ended."""
        ending = asyncio.create_task(self._end_idle())
        try:
            await super().shutdown(sockets)
        finally:
            ending.cancel()

    async def _end_idle(self) -> None:
        if self._handling is not None:
            quiet = 0.0
            while quiet < QUIET_SECONDS:
                await asyncio.sleep(_POLL_SECONDS)
                quiet = 0.0 if self._handling.count else quiet + _POLL_SECONDS
        self._drain.finish()


def force_exit(
    sig: int, cancel: Callable[[float], None], last_words: Callable[[], None]
) -> None:  # pragma: no cover - it ends the process, proven by tests/test_stop_at_once.py
    """End the process after a signal that asks to stop at once: ``cancel`` the calls in flight
    in Trino, within ``CANCEL_SECONDS``. Their answers sent, the server ends by itself; if it has
    not ``FORCE_SECONDS`` after the signal, write the ``last_words`` and exit."""
    end = time.monotonic() + FORCE_SECONDS
    cancel(CANCEL_SECONDS)
    time.sleep(max(0.0, end - time.monotonic()))
    log.warning("still not stopped %g s after the signal: the process ends now", FORCE_SECONDS)
    last_words()
    os._exit(128 + sig)


class StdioStop:
    """The stop of a stdio server on a signal. The first SIGTERM or SIGINT runs ``end`` in a
    thread: a handler runs inside whatever the main thread was doing, and what it interrupts may
    hold the very lock it needs. Once ``end`` returns True, the signal ends the process as if
    nobody had caught it; a signal received meanwhile changes nothing."""

    def __init__(self, end: Callable[[], bool]) -> None:
        """``end`` stops the server's work and says whether the signal must end the process."""
        self._end = end
        self._stopping = self._ended = False

    def install(self) -> None:
        """Catch both signals; called in the main thread."""
        signal.signal(signal.SIGTERM, self.on_signal)
        signal.signal(signal.SIGINT, self.on_signal)

    def on_signal(self, sig: int, _frame: FrameType | None) -> None:
        """The handler of both signals."""
        if self._ended:
            signal.signal(sig, signal.SIG_DFL)
            signal.raise_signal(sig)
        elif not self._stopping:
            self._stopping = True
            threading.Thread(target=self._stop, args=(sig,), name="mcp-stop").start()

    def _stop(self, sig: int) -> None:
        if self._end():
            self._ended = True
            os.kill(os.getpid(), sig)


def reserve_port(port: int) -> socket.socket:
    """A socket that listens on ``port``, taken before anything is served; ``OSError`` when
    another process has it. It listens at once: two sockets may share a port until one does."""
    taken = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name == "posix":  # pragma: no branch - elsewhere, it would share a port in use
            taken.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        taken.bind(("0.0.0.0", port))
        taken.listen()
    except OSError:
        taken.close()
        raise
    return taken


def _keep_event_streams_on_sigterm() -> None:
    """Stop sse-starlette from ending every event stream at the first SIGTERM."""
    try:
        from sse_starlette.sse import AppStatus
    except ImportError:  # pragma: no cover - an SDK without sse-starlette ends no stream
        return
    AppStatus.disable_automatic_graceful_drain()


def http_config(
    app: Any, *, header_seconds: float, on_header_timeout: Callable[[], Any], **settings: Any
) -> uvicorn.Config:
    """uvicorn's configuration for ``app`` and ``settings``, a connection that sends no complete
    request within ``header_seconds`` closed (0: never, uvicorn's own behaviour)."""
    config = uvicorn.Config(TrackRequests(app), **settings)
    if header_seconds > 0:
        config.http = with_header_timeout(
            header_seconds, keep_alive=config.timeout_keep_alive, on_closed=on_header_timeout
        )
    return config


def serve(  # pragma: no cover - process glue, proven by tests/test_instances.py
    app: Any,
    *,
    host: str,
    port: int,
    drain: Drain,
    delay: float,
    timeout: float,
    header_seconds: float = 0.0,
    on_header_timeout: Callable[[], Any] = lambda: None,
    force: Optional[Callable[[int], None]] = None,
    handling: Optional[Handling] = None,
    log_level: str = "warning",
    log_config: Any = None,
) -> None:
    """Serve ``app`` until a signal stops it: on SIGTERM, ``delay`` seconds of answers that
    close their connection, then at most ``timeout`` seconds for the calls in flight; the
    app's shutdown (its lifespan) runs last; on a second SIGTERM or SIGINT, ``force`` runs (see
    `force_exit`). ``handling`` counts the messages of the ``sse`` transport. A connection that
    sends no complete request within ``header_seconds`` is closed. ``log_config`` is uvicorn's
    (None leaves the logging as it is). Returns once the server has stopped."""
    _keep_event_streams_on_sigterm()
    config = http_config(
        CloseConnections(app, drain),
        header_seconds=header_seconds,
        on_header_timeout=on_header_timeout,
        host=host,
        port=port,
        log_level=log_level,
        log_config=log_config,
        timeout_graceful_shutdown=timeout,  # uvicorn types it int, and waits for a float too
    )
    try:
        _Server(config, drain, delay, force, handling).run()
    except KeyboardInterrupt:
        pass  # Ctrl+C: uvicorn raises SIGINT again once it has stopped, as uvicorn.run does
