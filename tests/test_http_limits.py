"""What one HTTP connection may hold: its headers on time, its body on time and within a size.

The connections are real ones, to uvicorn run in this process with the settings the server
gives it. No call the server accepts is refused by these bounds: the tests say so too.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
from dataclasses import replace

import pytest
import uvicorn
from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from akko_mcp_trino.__main__ import check_config
from akko_mcp_trino.app import adds_tools, build_asgi_app
from akko_mcp_trino.audit import InMemoryAudit
from akko_mcp_trino.config import Config
from akko_mcp_trino.extensions import Extension
from akko_mcp_trino.http_limits import (
    RequestBody,
    TrackRequests,
    _Connection,
    body_limit,
    with_header_timeout,
)
from akko_mcp_trino.metrics import Metrics
from akko_mcp_trino.server import build_server
from akko_mcp_trino.shutdown import http_config
from tests.tool_doubles import core_config


async def _echo(request):
    return PlainTextResponse(str(len(await request.body())))


def _app(**settings) -> RequestBody:
    """An echo of the size of a body at ``/mcp``, and at ``/other``, which is not bounded."""
    routes = [Route(path, _echo, methods=["GET", "POST"]) for path in ("/mcp", "/other")]
    return RequestBody(
        Starlette(routes=routes), **{"paths": ["/mcp"], "max_bytes": 10, "seconds": 0, **settings}
    )


@contextlib.asynccontextmanager
async def _serving(config: uvicorn.Config):
    """The server of ``config`` on a free port, until the block ends: its port."""
    server = uvicorn.Server(config)
    task = asyncio.create_task(server._serve())
    while not server.started:
        await asyncio.sleep(0.01)
    try:
        yield server.servers[0].sockets[0].getsockname()[1]
    finally:
        server.should_exit = True
        await task


def _config_of(app, header_seconds=0.0, closed=None, **settings) -> uvicorn.Config:
    closed = [] if closed is None else closed
    return http_config(
        app,
        header_seconds=header_seconds,
        on_header_timeout=lambda: closed.append(1),
        host="127.0.0.1",
        port=0,
        log_config=None,
        **settings,
    )


async def _until_closed(reader, seconds=5.0) -> bytes:
    return await asyncio.wait_for(reader.read(), seconds)


# The size and the time of a body.


def test_a_body_is_refused_past_its_size_declared_or_not():
    client = TestClient(_app())
    assert client.post("/mcp", content=b"x" * 10).text == "10"
    declared = client.post("/mcp", content=b"x" * 11)
    assert (declared.status_code, declared.text) == (
        413,
        "the request's body is larger than the 10 bytes this server reads",
    )
    assert client.post("/mcp", content=iter([b"x" * 6, b"x" * 6])).status_code == 413
    assert client.post("/mcp", content=iter([b"x" * 4, b"x" * 4])).text == "8"


def test_a_path_the_transport_does_not_serve_is_left_alone():
    client = TestClient(_app(no_stream=True))
    assert client.post("/other", content=b"x" * 50).text == "50"
    assert client.get("/other").status_code == 200
    assert client.post("/mcp/below", content=b"x" * 50).status_code == 413


def test_a_lifespan_reaches_the_app():
    with TestClient(_app()) as client:
        assert client.get("/mcp").status_code == 200


def test_a_declared_size_that_is_no_number_is_not_trusted():
    seen = []

    async def app(scope, receive, send):
        seen.append(await receive())

    async def receive():
        return {"type": "http.request", "body": b"x"}

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp",
        "headers": [(b"content-length", b"-1")],
    }
    guard = RequestBody(app, paths=["/mcp"], max_bytes=10, seconds=1)
    asyncio.run(guard(scope, receive, None))
    assert seen == [{"type": "http.request", "body": b"x", "more_body": False}]


_PARTIAL = b"POST /mcp HTTP/1.1\r\nHost: x\r\nContent-Length: 9\r\n\r\n1234"


def test_a_body_that_does_not_come_is_answered_408_and_its_connection_closed():
    async def go():
        async with _serving(_config_of(_app(seconds=0.2))) as port:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(_PARTIAL)
            answer = await _until_closed(reader)
            writer.close()
            return answer

    head, _, body = asyncio.run(go()).partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 408 ") and b"connection: close" in head.lower()
    assert body == b"the request's body was not received within 0.2 s"


def test_a_client_that_leaves_before_its_body_is_whole_reaches_no_app():
    reached = []

    async def app(scope, receive, send):
        reached.append(scope["type"])

    async def go():
        guard = RequestBody(app, paths=["/mcp"], max_bytes=10, seconds=5)
        async with _serving(_config_of(guard, lifespan="off")) as port:
            _, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(_PARTIAL)
            await writer.drain()
            await asyncio.sleep(0.1)
            writer.close()
            await asyncio.sleep(0.1)

    asyncio.run(go())
    assert reached == []


def test_the_limit_holds_the_longest_statement_however_it_is_escaped():
    """The largest call the server accepts: each character an escaped pair of surrogates."""
    config = core_config()
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "execute_query", "arguments": {"sql": "\U0001f600" * 100000}},
    }
    assert len(json.dumps(call)) > 1200000
    assert len(json.dumps(call)) < body_limit(config) < DEFAULT_MAX_REQUEST_BODY_SIZE
    columns = {"columns": ["\U0001f600" * 256] * config.profile_max_columns}
    assert len(json.dumps(columns)) < body_limit(replace(config, max_sql_chars=1000))
    # Never past the SDK's own limit, and that limit for tools this server does not know.
    assert body_limit(replace(config, max_sql_chars=10**7)) == DEFAULT_MAX_REQUEST_BODY_SIZE
    assert body_limit(config, other_tools=True) == DEFAULT_MAX_REQUEST_BODY_SIZE


def test_the_tools_of_a_plugin_or_an_extension_keep_the_limit_of_the_sdk():
    class WithTools(Extension):
        name = "with-tools"

        def tool_registrars(self):
            return [lambda *_: None]

    assert not adds_tools(core_config(), [Extension()])
    assert adds_tools(core_config(), [WithTools()])
    assert adds_tools(replace(core_config(), tool_plugins="mine"), [])


# The real application: the guard, the bounds, the SDK's transport.


def _served(**settings):
    config = replace(
        core_config(), transport="streamable-http", auth_enabled=False, auth_required=False
    )
    config = replace(config, **settings)
    audit, metrics = InMemoryAudit(), Metrics()
    mcp, _ = build_server(config)
    app = build_asgi_app(config, mcp, auth_provider=None, audit=audit, metrics=metrics)
    return app, audit, metrics


_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def test_a_body_too_large_is_refused_audited_and_counted():
    app, audit, metrics = _served(max_sql_chars=1000)
    with TestClient(app) as client:
        assert client.post("/mcp", content=b"x" * 500000, headers=_HEADERS).status_code == 413
    refused = [(line.reason, line.status) for line in audit.events]
    assert refused == [("payload_too_large", 413)]
    assert b'request_refusals_total{reason="payload_too_large"} 1.0' in metrics.render()[0]


def test_without_a_session_a_stream_outside_a_call_is_answered_405():
    """What the MCP specification asks of a server that offers no such stream; with sessions,
    the SDK still answers (400 here: the request names no session)."""
    stream = {**_HEADERS, "MCP-Protocol-Version": "2025-11-25"}
    with TestClient(_served(stateless_http=True)[0]) as client:
        answer = client.get("/mcp", headers=stream)
        assert (answer.status_code, answer.headers["allow"]) == (405, "POST")
    with TestClient(_served(stateless_http=False)[0]) as client:
        assert client.get("/mcp", headers=stream).status_code == 400


# The headers of a request.

_WHOLE = b"GET /mcp HTTP/1.1\r\nHost: x\r\n\r\n"

# The protocol uvicorn picks by itself.
_AUTO = "uvicorn.protocols.http.auto:AutoHTTPProtocol"
_PROTOCOLS = ["h11_impl:H11Protocol"]
if importlib.util.find_spec("httptools"):  # pragma: no cover - not a dependency
    _PROTOCOLS.append("httptools_impl:HttpToolsProtocol")


def _base(name):
    return uvicorn.importer.import_from_string(f"uvicorn.protocols.http.{name}")


@pytest.mark.parametrize("protocol", _PROTOCOLS)
def test_a_connection_that_sends_no_whole_request_is_closed(protocol):
    """Silent, with half its headers, or with half the headers of its second request."""

    async def go():
        closed = []
        config = _config_of(_app(), lifespan="off", timeout_keep_alive=1)
        config.http = with_header_timeout(
            0.3, keep_alive=0.3, on_closed=lambda: closed.append(1), base=_base(protocol)
        )
        async with _serving(config) as port:
            answers = []
            for sent in (b"", _WHOLE[:20], _WHOLE + _WHOLE[:20]):
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.write(sent)
                answers.append(await _until_closed(reader))
                writer.close()
            return answers, len(closed)

    (silent, half, second), closed = asyncio.run(go())
    assert (silent, half) == (b"", b"")
    assert second.startswith(b"HTTP/1.1 200 ") and second.count(b"HTTP/1.1") == 1
    assert closed == 3


@pytest.mark.parametrize("protocol", _PROTOCOLS)
def test_a_connection_in_use_or_kept_alive_is_not_closed(protocol):
    """A request longer than the bound is answered, and its connection serves the next one; a
    client that leaves on its own is not counted."""

    async def slow(request):
        await asyncio.sleep(0.6)
        return PlainTextResponse("late")

    async def go():
        closed = []
        app = Starlette(routes=[Route("/mcp", slow)])
        config = _config_of(app, lifespan="off")
        config.http = with_header_timeout(
            0.3, keep_alive=5, on_closed=lambda: closed.append(1), base=_base(protocol)
        )
        async with _serving(config) as port:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            for _ in range(2):
                writer.write(_WHOLE)
                assert (await asyncio.wait_for(reader.readuntil(b"late"), 5)).startswith(
                    b"HTTP/1.1 200 "
                )
                await asyncio.sleep(0.4)  # at rest, longer than the bound
            writer.close()
            await asyncio.sleep(0.5)
        return closed

    assert asyncio.run(go()) == []


def test_a_bound_of_0_leaves_uvicorn_as_it_is():
    assert _config_of(_app()).http == "auto"
    closing = _config_of(_app(), header_seconds=1).http
    assert issubclass(closing, uvicorn.importer.import_from_string(_AUTO))


def test_a_connection_already_closing_is_not_closed_twice():
    class Closing:
        def is_closing(self):
            return True

    closed = []

    async def go():
        connection = _Connection(60, 5, lambda: closed.append(1))
        connection.opened(Closing())
        connection._expired()
        connection.lost()
        connection.request_started()
        connection.request_ended()  # its request ends after it: nothing to wait for
        assert connection._timer is None

    asyncio.run(go())
    assert closed == []


def test_a_request_without_a_tracked_connection_is_served():
    assert TestClient(TrackRequests(_app())).get("/mcp").status_code == 200


# The settings.


def test_the_two_times_are_read_checked_and_said(monkeypatch, capsys):
    names = ("MCP_REQUEST_HEADER_SECONDS", "MCP_REQUEST_BODY_SECONDS")
    for name in names:
        monkeypatch.delenv(name, raising=False)
    config = Config.from_env()
    assert (config.request_header_seconds, config.request_body_seconds) == (30.0, 30.0)
    check_config(config)
    out = capsys.readouterr().out
    assert "HTTP requests: headers received within 30 s, a body of 1615744 bytes at most" in out
    monkeypatch.setenv(names[0], "0")
    monkeypatch.setenv(names[1], "2.5")
    check_config(Config.from_env())
    out = capsys.readouterr().out
    assert "headers received without a time limit" in out and "at most received within 2.5 s" in out
    for name in names:
        for value in ("-1", "nan", "inf"):
            monkeypatch.setenv(name, value)
            assert any(p.startswith(f"{name}=") for p in Config.from_env().problems())
        monkeypatch.setenv(name, "30")
