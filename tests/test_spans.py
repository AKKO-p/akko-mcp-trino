"""MCP_OTEL (docs/en/operations.md, OpenTelemetry): off, no span leaves the server even with an
OpenTelemetry SDK in the process; on, the server's own spans, named and described as the
conventions say, without a message, a statement or a person."""

from __future__ import annotations

import contextlib
import threading
import time

import anyio
import pytest
import uvicorn
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode
from trino.exceptions import TrinoUserError

from akko_mcp_trino import auth, spans
from akko_mcp_trino.app import build_asgi_app
from akko_mcp_trino.audit import (
    InMemoryAudit,
    reset_current_mcp_session,
    reset_current_trace,
    session_digest,
    set_current_mcp_session,
    set_current_trace,
)
from akko_mcp_trino.config import OTEL_MODES, Config
from akko_mcp_trino.server import build_server
from tests.test_integration_transports import _config, _FakeJwks, _free_port, _token
from tests.tool_doubles import core_config

CANARY = "SPAN-CANARY-5e1b"
SECRET_MESSAGE = "Access Denied: a message that quotes SPAN-CANARY-5e1b"

# An OpenTelemetry SDK in the process, as an auto-instrumentation agent installs one: the MCP
# SDK's own spans (the client's here, and the server's when they are not removed) reach it.
_PLATFORM = InMemorySpanExporter()


@pytest.fixture(scope="module")
def platform_sdk():
    if not isinstance(trace.get_tracer_provider(), TracerProvider):
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(_PLATFORM))
        trace.set_tracer_provider(provider)
    return _PLATFORM


@pytest.fixture
def ours():
    """The server's spans, to an exporter of the test's."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    spans.start(core_config(otel="on"), provider=provider)
    yield exporter
    spans.stop()


class _Cursor:
    """A stand-in Trino cursor: one row, a query id, the headers it was sent; ``fail`` raises
    Trino's refusal, with a message that quotes a value."""

    def __init__(self, sent: dict, fail: bool) -> None:
        self.description, self.query_id = [("name",)], None
        self._sent, self._fail = sent, fail

    def execute(self, sql, params=None):
        self.query_id = "20261210_101500_00007_spans"
        self._sent["sql"] = sql
        if self._fail:
            raise TrinoUserError(
                {
                    "errorName": "PERMISSION_DENIED",
                    "errorType": "USER_ERROR",
                    "message": SECRET_MESSAGE,
                },
                self.query_id,
            )

    def fetchone(self):
        given, self._given = getattr(self, "_given", False), True
        return None if given else self.fetchmany(1)[0]

    def fetchmany(self, n):
        return [(CANARY,)]

    def cancel(self):
        pass


def _connect(sent: dict, fail: bool = False):
    def connect(**kw):
        sent["headers"] = dict(kw.get("http_headers") or {})
        return type("C", (), {"cursor": lambda self: _Cursor(sent, fail)})()

    return connect


@contextlib.contextmanager
def _served(otel: str):
    port = _free_port()
    cfg = Config(**{**_config("streamable-http", port).__dict__, "otel": otel})
    audit = InMemoryAudit()
    mcp, _ = build_server(cfg, audit=audit)
    provider = auth.JwksJwtAuth(
        cfg.jwks_url, cfg.oidc_issuer, cfg.oidc_audience, jwks_client=_FakeJwks()
    )
    app = build_asgi_app(cfg, mcp, auth_provider=provider, audit=audit)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}/mcp", audit, mcp
    finally:
        server.should_exit = True


def _call(url: str, sql: str, reply: bool = False):
    """The text of the reply to an ``execute_query`` of ``sql``; the reply itself with
    ``reply``."""
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared._httpx_utils import create_mcp_http_client

    async def go():
        http = create_mcp_http_client(headers={"Authorization": f"Bearer {_token('alice')}"})
        async with streamable_http_client(url, http_client=http) as (read, write, *_):
            async with ClientSession(read, write) as s:
                await s.initialize()
                await s.list_tools()
                answer = await s.call_tool("execute_query", {"sql": sql})
                return answer if reply else answer.content[0].text

    return anyio.run(go)


def _everything(span) -> str:
    """All a span carries, as text: name, attributes, status, events."""
    return repr((span.name, dict(span.attributes), span.status.description, list(span.events)))


# ---- the setting


def test_mcp_otel_is_off_by_default_read_and_checked(monkeypatch):
    assert Config.__dataclass_fields__["otel"].default == "off"
    assert OTEL_MODES == ("off", "on")
    monkeypatch.setenv("MCP_OTEL", " ON ")
    assert Config.from_env().otel == "on"
    assert "MCP_OTEL='maybe': expected one of off, on" in core_config(otel="maybe").problems()
    assert not [p for p in core_config(otel="on").problems() if "MCP_OTEL" in p]


def test_on_without_the_extra_refuses_to_start_and_says_why(monkeypatch):
    monkeypatch.setattr(spans, "find_spec", lambda name: None)
    assert not spans.sdk_installed()
    assert spans.problems(core_config(otel="on")) == [spans.MISSING_EXTRA]
    assert spans.problems(core_config(otel="off")) == []
    with pytest.raises(ValueError, match=r"needs the otel extra"):
        build_server(core_config(otel="on"), mcp_factory=lambda *a, **k: _Mcp())


def test_the_extra_is_found_when_installed_and_missing_when_its_package_is(monkeypatch):
    assert spans.sdk_installed()

    def absent(name):
        raise ModuleNotFoundError(name)

    monkeypatch.setattr(spans, "find_spec", absent)
    assert not spans.sdk_installed()


def test_check_says_what_each_mode_sends():
    assert "no span leaves the server" in spans.check_line(core_config(otel="off"))
    on = spans.check_line(core_config(otel="on"))
    assert "own spans" in on and "without a statement, a message or a person" in on


def test_check_names_the_mode_and_the_missing_extra(monkeypatch, capsys):
    from akko_mcp_trino import __main__ as entry

    monkeypatch.setattr(spans, "sdk_installed", lambda: False)
    assert entry.check_config(core_config(otel="on")) == 2
    out = capsys.readouterr().out
    assert "opentelemetry: on" in out and f"PROBLEM: {spans.MISSING_EXTRA}" in out


# ---- off


class _Mcp:
    """What build_server needs of an MCP server, with the SDK's span middleware first."""

    def __init__(self) -> None:
        sdk = type("OpenTelemetryMiddleware", (), {})()
        self.middleware: list = [sdk, object()]

    def tool(self, *a, **k):
        return lambda fn: fn

    def remove_tool(self, name):
        pass


def test_the_sdk_span_middleware_is_removed_whatever_the_mode():
    from mcp.server.mcpserver import MCPServer

    real = MCPServer("t")
    assert any(type(m).__name__ == spans.SDK_MIDDLEWARE for m in real.middleware)
    assert spans.drop_sdk_spans(real) == 1
    assert not any(type(m).__name__ == spans.SDK_MIDDLEWARE for m in real.middleware)
    assert spans.drop_sdk_spans(object()) == 0
    for mode in OTEL_MODES:
        mcp = _Mcp()
        build_server(core_config(otel=mode), mcp_factory=lambda *a, **k: mcp)
        names = [type(m).__name__ for m in mcp.middleware]
        assert spans.SDK_MIDDLEWARE not in names
        # the binding, the span with on, the progress, and the audit of a call no tool ran for
        assert len(names) == (5 if mode == "on" else 4)


def test_off_sends_no_span_even_with_an_sdk_in_the_process(platform_sdk, monkeypatch):
    """A real MCP client calls a real server over HTTP, an OpenTelemetry SDK installed in the
    process: the client's spans reach it, which proves it records, and no span of the server's
    does: no SERVER span, nothing of the server's scope."""
    import akko_mcp_trino.trino_client as tc

    sent: dict = {}
    monkeypatch.setattr(tc.trino.dbapi, "connect", _connect(sent))
    platform_sdk.clear()
    with _served("off") as (url, audit, _):
        assert CANARY in _call(url, "SELECT name FROM tpch.tiny.nation")
    recorded = platform_sdk.get_finished_spans()
    assert any(s.name == "MCP send tools/call execute_query" for s in recorded), recorded
    assert not [s for s in recorded if s.kind == SpanKind.SERVER]
    assert not [s for s in recorded if s.instrumentation_scope.name == spans.SCOPE]
    assert "traceparent" not in sent["headers"]
    assert audit.events[0].trace_id  # the audit still reads the client's trace
    assert not spans.enabled()


# ---- on


def test_on_a_call_is_one_server_span_over_one_client_span_per_query(
    platform_sdk, ours, monkeypatch
):
    import akko_mcp_trino.trino_client as tc

    sent: dict = {}
    monkeypatch.setattr(tc.trino.dbapi, "connect", _connect(sent))
    platform_sdk.clear()
    with _served("on") as (url, audit, _):
        assert CANARY in _call(url, "SELECT name FROM tpch.tiny.nation")
    finished = ours.get_finished_spans()
    server = [s for s in finished if s.kind == SpanKind.SERVER]
    assert [s.name for s in server] == [
        "initialize",
        "notifications/initialized",
        "tools/list",
        "tools/call execute_query",
    ]
    call = server[-1]
    (query,) = [s for s in finished if s.kind == SpanKind.CLIENT]
    event = audit.events[0]
    assert dict(call.attributes) == {
        "mcp.method.name": "tools/call",
        "network.transport": "tcp",
        "akko.mcp_trino.identity_mode": "service",
        "mcp.protocol.version": call.attributes["mcp.protocol.version"],
        "jsonrpc.request.id": event.rpc_id,
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.tool.name": "execute_query",
        "akko.mcp_trino.request_id": event.request_id,
    }
    assert event.mcp_session == ""  # no session: none named
    # The server's span is a child of the client's, the one the client put in _meta.
    client_call = next(
        s
        for s in platform_sdk.get_finished_spans()
        if s.name == "MCP send tools/call execute_query"
    )
    assert call.context.trace_id == client_call.context.trace_id
    assert call.parent.span_id == client_call.context.span_id
    assert format(call.context.trace_id, "032x") == event.trace_id
    # The Trino query: a child of the call, its traceparent sent to Trino, its id recorded.
    assert query.name == "SELECT tpch.tiny.nation"
    assert query.parent.span_id == call.context.span_id
    assert dict(query.attributes) == {
        "db.system.name": "trino",
        "server.address": "h",
        "server.port": 8080,
        "db.namespace": "c",
        "db.operation.name": "SELECT",
        "db.collection.name": "tpch.tiny.nation",
        "trino.query_id": "20261210_101500_00007_spans",
        "db.response.returned_rows": 1,
    }
    ids = query.get_span_context()
    assert sent["headers"]["traceparent"] == (f"00-{ids.trace_id:032x}-{ids.span_id:016x}-01")
    for span in (call, query):
        assert span.status.status_code == StatusCode.UNSET
        assert not span.events
        assert CANARY not in _everything(span) and "SELECT name" not in _everything(span)
        assert not {"db.query.text", "gen_ai.tool.call.arguments", "client.address"} & set(
            span.attributes
        )


def test_on_a_refused_query_names_its_error_and_never_its_message(platform_sdk, ours, monkeypatch):
    import akko_mcp_trino.trino_client as tc

    sent: dict = {}
    monkeypatch.setattr(tc.trino.dbapi, "connect", _connect(sent, fail=True))
    with _served("on") as (url, audit, _):
        answer = _call(url, "SELECT name FROM tpch.sf1.region", reply=True)
    assert answer.is_error is True, "Trino's refusal is an MCP tool error"
    finished = ours.get_finished_spans()
    call = next(s for s in finished if s.name == "tools/call execute_query")
    query = next(s for s in finished if s.kind == SpanKind.CLIENT)
    assert audit.events[0].error == "USER_ERROR:PERMISSION_DENIED"
    assert call.attributes["error.type"] == "USER_ERROR:PERMISSION_DENIED"
    assert query.attributes["error.type"] == "PERMISSION_DENIED"
    assert "db.response.returned_rows" not in query.attributes
    for span in (call, query):
        assert span.status.status_code == StatusCode.ERROR
        assert span.status.description is None
        assert not span.events
        assert "Access Denied" not in _everything(span) and CANARY not in _everything(span)


def test_on_a_failure_of_the_request_is_a_code_without_a_message(ours):
    from mcp.shared.exceptions import MCPError
    from pydantic import BaseModel, ValidationError

    middleware = spans.server_spans("jwt", "stdio")

    class _Ctx:
        method, params, protocol_version, request_id, meta = (
            "tools/call",
            {"name": 3},
            None,
            None,
            None,
        )

    async def run(failure):
        async def fail(ctx):
            raise failure

        with pytest.raises(type(failure)):
            await middleware(_Ctx(), fail)

    class _Model(BaseModel):
        x: int

    try:
        _Model(x="not a number")
    except ValidationError as exc:
        invalid = exc
    for failure in (
        MCPError(-32601, f"{CANARY} unknown"),
        invalid,
        RuntimeError(f"{CANARY} unexpected"),
    ):
        anyio.run(run, failure)
    codes = [s.attributes["error.type"] for s in ours.get_finished_spans()]
    assert codes == ["-32601", "-32602", "RuntimeError"]
    for span in ours.get_finished_spans():
        assert span.name == "tools/call"  # a name that is not text names no tool
        assert span.attributes["network.transport"] == "pipe"
        assert span.status.description is None and not span.events
        assert CANARY not in _everything(span)


def test_on_a_tool_error_without_a_code_of_its_own_is_a_tool_error(ours):
    middleware = spans.server_spans("jwt", "streamable-http")

    class _Ctx:
        method, params, protocol_version, request_id, meta = (
            "tools/call",
            {"name": "plugin_tool"},
            "2025-11-25",
            7,
            None,
        )

    async def answer(result):
        async def reply(ctx):
            return result

        return await middleware(_Ctx(), reply)

    from mcp_types import CallToolResult

    anyio.run(answer, {"isError": True})
    anyio.run(answer, CallToolResult(content=[], is_error=True))
    anyio.run(answer, {"isError": False})
    types = [s.attributes.get("error.type") for s in ours.get_finished_spans()]
    assert types == ["tool_error", "tool_error", None]


def test_the_trace_a_request_belongs_to_is_the_parent_of_its_span(ours):
    middleware = spans.server_spans("jwt", "streamable-http")
    trace_id, parent = "4bf92f3577b34da6a3ce929d0e0e4736", "00f067aa0ba902b7"

    class _Ctx:
        method, params, protocol_version, request_id, meta = "ping", None, None, None, None

    async def ok(ctx):
        return {}

    token = set_current_trace(trace_id, parent, "edge")
    session = set_current_mcp_session("a session id")
    try:
        anyio.run(middleware, _Ctx(), ok)
    finally:
        reset_current_mcp_session(session)
        reset_current_trace(token)
    (span,) = ours.get_finished_spans()
    assert span.name == "ping"
    # The session as the audit names it: a digest, never the id.
    assert span.attributes["mcp.session.id"] == session_digest("a session id")
    assert "a session id" not in _everything(span)
    assert format(span.context.trace_id, "032x") == trace_id
    assert format(span.parent.span_id, "016x") == parent and span.parent.is_remote


def test_off_or_outside_a_call_nothing_is_recorded(monkeypatch):
    spans.stop()
    assert not spans.enabled()

    class _Ctx:
        method, params, protocol_version, request_id, meta = "ping", None, None, None, None

    async def ok(ctx):
        return "answered"

    assert anyio.run(spans.server_spans("jwt", "stdio"), _Ctx(), ok) == "answered"
    spans.call_ended("r", "E")  # no tracer: nothing to annotate
    with spans.trino_span(core_config(), "SELECT 1") as span:
        assert span is None


def test_a_query_outside_a_call_or_without_a_word_is_named_plainly(ours):
    with spans.trino_span(core_config(), "SELECT 1", traced=False) as span:
        assert span is None
    with spans.trino_span(core_config(trino_catalog=""), "(1)", "t.s.x") as span:
        span.ended(None, None, RuntimeError("x"))
    with spans.trino_span(core_config(), "  show catalogs") as span:
        span.ended(123, 0, None)
    first, second = ours.get_finished_spans()
    assert first.name == "trino" and "db.namespace" not in first.attributes
    assert "db.operation.name" not in first.attributes
    assert "db.collection.name" not in first.attributes
    assert first.attributes["error.type"] == "RuntimeError"
    assert second.name == "SHOW" and "trino.query_id" not in second.attributes
    assert second.attributes["db.response.returned_rows"] == 0


def test_call_ended_annotates_only_a_recording_span(ours):
    spans.call_ended("r1", "E")  # no current span: nothing to annotate
    tracer = TracerProvider().get_tracer("t")
    with trace.use_span(trace.NonRecordingSpan(trace.INVALID_SPAN_CONTEXT)):
        spans.call_ended("r1", "E")
    assert tracer is not None and not ours.get_finished_spans()


def test_start_uses_the_platform_provider_then_stop_sends_what_is_left(platform_sdk):
    assert spans.start(core_config(otel="off")) is None and not spans.enabled()
    provider = spans.start(core_config(otel="on"))
    assert provider is trace.get_tracer_provider() and spans.enabled()
    spans.stop()
    assert not spans.enabled()
    spans.stop()  # twice: nothing left to send


def test_without_a_platform_sdk_provider_the_server_builds_its_own(monkeypatch):
    built = object()
    monkeypatch.setattr(spans, "_platform_provider", lambda: None)
    monkeypatch.setattr(spans, "_own_provider", lambda: _Provider(built))
    assert spans.start(core_config(otel="on")) is not None
    spans.stop()


class _Provider:
    def __init__(self, tracer):
        self._tracer = tracer

    def get_tracer(self, *a):
        return self._tracer


def test_a_tool_error_keeps_the_code_the_audit_gave_it(ours):
    middleware = spans.server_spans("jwt", "stdio")

    class _Ctx:
        method, params, protocol_version, request_id, meta = (
            "tools/call",
            {"name": "execute_query"},
            None,
            None,
            None,
        )

    async def failed(ctx):
        spans.call_ended("", "USER_ERROR:PERMISSION_DENIED")  # over stdio, no request id yet
        return {"isError": True}

    anyio.run(middleware, _Ctx(), failed)
    (span,) = ours.get_finished_spans()
    assert span.attributes["error.type"] == "USER_ERROR:PERMISSION_DENIED"
    assert spans.REQUEST_ID not in span.attributes


def test_a_tool_name_and_an_id_the_client_chose_are_kept_printable_and_bounded(ours):
    middleware = spans.server_spans("jwt", "stdio")

    class _Ctx:
        method, params, protocol_version, request_id, meta = (
            "tools/call",
            {"name": "probe\n" + "x" * 300},
            None,
            "id\r\n" + "9" * 300,
            None,
        )

    async def ok(ctx):
        return {}

    anyio.run(middleware, _Ctx(), ok)
    (span,) = ours.get_finished_spans()
    tool = span.attributes["gen_ai.tool.name"]
    assert (
        tool == "probe?" + "x" * (spans.TOOL_NAME_CHARS - 6) and span.name == f"tools/call {tool}"
    )
    assert span.attributes["jsonrpc.request.id"] == "id??" + "9" * 60
