"""What one HTTP connection may hold: the time to send a request, and the size of its body.

Three bounds, none of which refuses a call the server could have served:

* **The headers.** uvicorn closes an idle connection after an answer, and waits without limit for
  a first request. A connection that sent no complete request (its headers) within
  ``MCP_REQUEST_HEADER_SECONDS`` is closed (`with_header_timeout`), so that connections that
  say nothing do not hold the process's file descriptors for ever. A connection with a request in
  progress, an event stream included, is never closed by this bound.
* **The time of the body.** A body not received whole within ``MCP_REQUEST_BODY_SECONDS`` is
  answered 408, and its connection is closed.
* **The size of the body.** Past `body_limit`, a body is answered 413: before it is read when
  ``Content-Length`` says so, else as soon as it passes the limit. The limit follows
  ``MCP_MAX_SQL_CHARS``: no call the server accepts is larger.

The last two are kept by `RequestBody`, in front of the MCP transport and behind the identity
guard: a request without a valid token is refused before its body is read, and the guard writes
the audit line and counts the refusal as it does for every other answer of the transport.
"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable, Collection, MutableMapping, Optional

from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE
from starlette.responses import PlainTextResponse, Response
from uvicorn.protocols.http.auto import AutoHTTPProtocol

from .config import Config

_Message = MutableMapping[str, Any]
_Receive = Callable[[], Awaitable[_Message]]
_Send = Callable[[_Message], Awaitable[None]]

# The most bytes one character takes in JSON: two escaped surrogates, 😀.
JSON_BYTES_PER_CHAR = 12
# The longest column name a call is expected to carry, for the list profile_table takes.
COLUMN_NAME_CHARS = 256
# The rest of a request: the envelope, the client's _meta, the other arguments.
ENVELOPE_BYTES = 256 * 1024
# The key of the connection in the state uvicorn gives each request.
_CONNECTION = "mcp-trino-connection"


def body_limit(config: Config, *, other_tools: bool = False) -> int:
    """The most bytes of one request's body: the longest statement and the longest list of
    columns the tools accept, escaped, and their envelope; the MCP SDK's own limit (4 MiB) when
    that is lower, or with ``other_tools``, whose arguments this server does not know."""
    if other_tools:
        return DEFAULT_MAX_REQUEST_BODY_SIZE
    chars = config.max_sql_chars + config.profile_max_columns * COLUMN_NAME_CHARS
    return min(chars * JSON_BYTES_PER_CHAR + ENVELOPE_BYTES, DEFAULT_MAX_REQUEST_BODY_SIZE)


def _declared_size(scope: _Message) -> int:
    for name, value in scope.get("headers", []):
        if name.lower() == b"content-length" and value.isdigit():
            return int(value)
    return 0


class RequestBody:
    """ASGI middleware: reads the body of a request to the MCP transport, within its size and
    its time, then hands it over whole. The paths an extension serves are left as they are."""

    def __init__(
        self,
        app: Any,
        *,
        paths: Collection[str],
        max_bytes: int,
        seconds: float,
        no_stream: bool = False,
    ) -> None:
        """Wrap ``app`` for the requests to ``paths`` and below; ``seconds`` 0 sets no time.
        With ``no_stream``, a ``GET`` is answered 405: the server offers no stream outside a
        call, which is how the MCP specification says it."""
        self._app = app
        self._paths = tuple(paths)
        self._max, self._seconds, self._no_stream = max_bytes, seconds, no_stream

    def _covers(self, path: str) -> bool:
        return any(path == p or path.startswith(p.rstrip("/") + "/") for p in self._paths)

    async def __call__(self, scope: _Message, receive: _Receive, send: _Send) -> None:
        """Serve ``scope``, or refuse it: 405, 408 or 413."""
        if scope["type"] != "http" or not self._covers(scope["path"]):
            await self._app(scope, receive, send)
            return
        if self._no_stream and scope["method"] == "GET":
            await Response(status_code=405, headers={"Allow": "POST"})(scope, receive, send)
            return
        if _declared_size(scope) > self._max:
            await self._too_large(scope, receive, send)
            return
        body = bytearray()
        more = True
        late = False
        try:
            async with asyncio.timeout(self._seconds or None):
                while more and len(body) <= self._max:
                    message = await receive()
                    if message["type"] != "http.request":
                        return  # the client left, or the server stops: no call was asked for
                    body += message.get("body", b"")
                    more = message.get("more_body", False)
        except TimeoutError:
            late = True
        if len(body) > self._max:
            await self._too_large(scope, receive, send)
            return
        if late:
            await PlainTextResponse(
                f"the request's body was not received within {self._seconds:g} s",
                status_code=408,
                headers={"Connection": "close"},
            )(scope, receive, send)
            return
        whole: list[_Message] = [
            {"type": "http.request", "body": bytes(body), "more_body": False},
        ]

        async def replay() -> _Message:
            return whole.pop() if whole else await receive()

        await self._app(scope, replay, send)

    async def _too_large(self, scope: _Message, receive: _Receive, send: _Send) -> None:
        await PlainTextResponse(
            f"the request's body is larger than the {self._max} bytes this server reads",
            status_code=413,
        )(scope, receive, send)


class _Connection:
    """The time a connection has left to send a request: none while one is in progress."""

    def __init__(
        self,
        seconds: float,
        keep_alive: float,
        on_closed: Callable[[], Any],
    ) -> None:
        self._seconds, self._keep_alive, self._on_closed = seconds, keep_alive, on_closed
        self._transport: Optional[asyncio.Transport] = None
        self._timer: Optional[asyncio.TimerHandle] = None
        self._requests = 0

    def opened(self, transport: asyncio.Transport) -> None:
        self._transport = transport
        self._arm(self._seconds)

    def _arm(self, seconds: float) -> None:
        self._timer = asyncio.get_running_loop().call_later(seconds, self._expired)

    def _disarm(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def request_started(self) -> None:
        self._requests += 1
        self._disarm()

    def request_ended(self) -> None:
        self._requests -= 1
        # uvicorn closes an idle connection itself, after its keep-alive time: this bound comes
        # later, for a next request begun and never finished.
        if self._transport is not None and not self._requests:
            self._arm(self._seconds + self._keep_alive)

    def lost(self) -> None:
        self._transport = None
        self._disarm()

    def _expired(self) -> None:
        if self._transport is not None and not self._transport.is_closing():
            self._on_closed()
            self._transport.close()


def with_header_timeout(
    seconds: float,
    *,
    keep_alive: float,
    on_closed: Callable[[], Any],
    base: type[asyncio.Protocol] = AutoHTTPProtocol,
) -> type[asyncio.Protocol]:
    """uvicorn's HTTP protocol, the one it picks itself, closing a connection that sent no
    complete request within ``seconds`` (its ``http`` setting); ``on_closed`` is called for each
    one closed. ``keep_alive`` is uvicorn's own time for an idle connection.

    Nothing of uvicorn's parsing is read: the connection travels in the state uvicorn copies
    into each request, and `TrackRequests`, around the served app, says when a request starts
    and ends. Without `TrackRequests`, a connection in use would be closed."""

    class HeaderTimeout(base):  # type: ignore[valid-type,misc]  # a class chosen at run time
        def __init__(self, *args: Any, app_state: dict[str, Any], **kwargs: Any) -> None:
            self._mcp_connection = _Connection(seconds, keep_alive, on_closed)
            state = {**app_state, _CONNECTION: self._mcp_connection}
            super().__init__(*args, app_state=state, **kwargs)

        def connection_made(self, transport: Any) -> None:
            super().connection_made(transport)
            self._mcp_connection.opened(transport)

        def connection_lost(self, exc: Optional[Exception]) -> None:
            self._mcp_connection.lost()
            super().connection_lost(exc)

    return HeaderTimeout


class TrackRequests:
    """ASGI middleware, the outermost: tells the connection of `with_header_timeout` that a
    request is in progress. Without such a connection, it does nothing."""

    def __init__(self, app: Any) -> None:
        """Wrap ``app``."""
        self._app = app

    async def __call__(self, scope: _Message, receive: _Receive, send: _Send) -> None:
        """Serve ``scope``, its connection marked as in use meanwhile."""
        connection = (scope.get("state") or {}).pop(_CONNECTION, None)
        if connection is None:
            await self._app(scope, receive, send)
            return
        connection.request_started()
        try:
            await self._app(scope, receive, send)
        finally:
            connection.request_ended()
