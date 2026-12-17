"""Every error a tool answers is an MCP tool error (``isError: true``), as the specification of
MCP asks: a tool execution error is reported in the tool's result with ``isError: true``. The
text is the JSON the tools always answered, ``{"error", "kind", …}``; the flag is the only
change. One path makes the error (`akko_mcp_trino.errors.tool_error`), for the built-in tools,
the tools a plugin adds and the gate's refusals alike."""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from typing import Any

import anyio
import pydantic_core
import pytest
from mcp import Client
from mcp.types import CallToolResult

import akko_mcp_trino.trino_client as tc
from akko_mcp_trino.audit import InMemoryAudit, LoggingAudit
from akko_mcp_trino.errors import tool_error
from akko_mcp_trino.execution import Refusal
from akko_mcp_trino.metrics import Metrics
from akko_mcp_trino.server import build_server
from akko_mcp_trino.tools import audited
from tests.tool_doubles import core_config

ERROR = {"error": "no such thing", "kind": "invalid_argument"}
# The revisions of a client: 2025-11-25 (declares itself once) and 2026-07-28 (in each request).
LEGACY, MODERN = "legacy", "2026-07-28"


def _served(calls, registrars=(), config=None, audit=None, metrics=None):
    """``calls`` made by a real MCP client, which checks each answer against the tool's
    output schema, to a real server in memory."""
    server, _ = build_server(
        config or core_config(),
        audit=audit,
        metrics=metrics,
        extra_tool_registrars=registrars,
    )
    answers = []

    async def run():
        async with Client(server) as client:
            for name, arguments in calls:
                answers.append(await client.call_tool(name, arguments))

    anyio.run(run)
    return answers


def _error(answer) -> dict:
    assert isinstance(answer, CallToolResult) and answer.is_error is True
    assert answer.structured_content is None, "an error is text only"
    (block,) = answer.content
    return json.loads(block.text)


def test_one_path_makes_every_tool_error():
    out = tool_error('{"error":"x","kind":"other"}')
    assert out.is_error is True and out.structured_content is None
    assert out.content[0].text == '{"error":"x","kind":"other"}'
    refusal = Refusal("busy", "full", "later").result()
    assert refusal.is_error and json.loads(refusal.content[0].text)["kind"] == "busy"


def test_an_error_as_a_dict_keeps_the_text_the_sdk_gave_it():
    out = tool_error(ERROR)
    assert out.content[0].text == pydantic_core.to_json(ERROR, indent=2).decode()


def test_a_built_in_tool_error_is_a_tool_error_with_the_same_json():
    (bad_offset, bad_cursor, write) = _served(
        [
            ("list_catalogs", {"offset": -1}),
            ("search_columns", {"text": "x", "cursor": "not-a-cursor"}),
            ("execute_query", {"sql": "DELETE FROM t"}),
        ]
    )
    assert _error(bad_offset)["kind"] == "invalid_argument"
    assert _error(bad_cursor)["kind"] == "invalid_argument", "a cursor's error too"
    assert _error(write)["kind"] == "read_only"


def test_trinos_refusal_is_a_tool_error_and_its_line_and_metric_say_error(monkeypatch):
    def refused(self, sql, user=None, **kw):
        raise PermissionError("Access Denied: Cannot select from table t")

    monkeypatch.setattr(tc.TrinoClient, "query", refused)
    metrics = Metrics()
    metrics.known_tools(["execute_query"])
    log = logging.getLogger("tool-errors-test")
    log.propagate = False
    sink = InMemoryAudit()

    class _Both:
        def record(self, event):
            sink.record(event)
            LoggingAudit(log, metrics=metrics).record(event)

    (answer,) = _served([("execute_query", {"sql": "SELECT 1"})], audit=_Both(), metrics=metrics)
    assert _error(answer)["kind"] == "permission"
    (line,) = [event.as_dict() for event in sink.events]
    assert line["event"] == "tool_call" and line["ok"] is False and line["error"]
    calls = "mcp_trino_tool_calls_total"
    assert (
        metrics.registry.get_sample_value(calls, {"tool": "execute_query", "outcome": "error"}) == 1
    )
    assert not metrics.registry.get_sample_value(
        calls, {"tool": "execute_query", "outcome": "refused"}
    )


def test_an_answer_is_unchanged(monkeypatch):
    monkeypatch.setattr(
        tc.TrinoClient,
        "query",
        lambda self, sql, user=None, **kw: {
            "columns": ["c"],
            "rows": [["tpch"]],
            "row_count": 1,
            "truncated": False,
        },
    )
    (answer,) = _served([("list_catalogs", {})])
    assert answer.is_error is False and "tpch" in answer.content[0].text


def _plugin(mcp, client):
    """A plugin's tools with the SDK's default structured output, so an output schema."""

    @mcp.tool()
    def text_error() -> str:
        return json.dumps(ERROR)

    @mcp.tool()
    def dict_error() -> dict[str, Any]:
        return dict(ERROR)

    @mcp.tool()
    def dict_answer() -> dict[str, int]:
        return {"rows": 1}

    @mcp.tool()
    def own_result() -> CallToolResult:
        return CallToolResult(content=[], is_error=False)


def test_a_plugins_error_with_an_output_schema_is_a_tool_error_without_structured_content():
    server, _ = build_server(core_config(), extra_tool_registrars=[_plugin])
    schemas = {t.name: t.output_schema for t in anyio.run(server.list_tools)}
    assert schemas["text_error"] and schemas["dict_error"], "the case of an output schema"
    text, as_dict, answer, own = _served(
        [("text_error", {}), ("dict_error", {}), ("dict_answer", {}), ("own_result", {})],
        registrars=[_plugin],
    )
    assert _error(text) == ERROR
    assert _error(as_dict) == ERROR
    assert as_dict.content[0].text == pydantic_core.to_json(ERROR, indent=2).decode()
    assert answer.is_error is False and answer.structured_content == {"rows": 1}
    assert own.is_error is False and own.content == []


def test_a_call_past_its_budget_is_a_tool_error():
    import time

    tool = audited(None, lambda: time.sleep(0.3) or "{}", budget_seconds=0.05)
    out = anyio.run(tool)
    assert isinstance(out, CallToolResult) and out.is_error is True
    assert json.loads(out.content[0].text)["kind"] == "time_budget"


# ---- what a refusal's line names over streamable HTTP without a session (the default)


@pytest.mark.parametrize("mode", [LEGACY, MODERN])
def test_without_a_session_a_refusal_names_no_session_and_a_legacy_client_no_mcp_client(
    monkeypatch, mode
):
    """Over streamable HTTP without a session (``MCP_STATELESS_HTTP=true``, the default),
    the ``refused`` line of a call the gate refuses has an empty ``mcp_session``; its
    ``mcp_client`` is empty for a client of the 2025-11-25 revision, which declares itself
    in the initialization only, and kept for one of the 2026-07-28 revision, which declares
    itself in every request. The line of the call that ran says the same."""
    import threading
    import time

    import uvicorn
    from mcp.client.client import Client as ModeClient
    from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

    from akko_mcp_trino import auth
    from akko_mcp_trino.app import build_asgi_app
    from tests.test_integration_transports import (
        _config,
        _fake_connect,
        _FakeJwks,
        _free_port,
        _token,
    )

    monkeypatch.setattr(tc.trino.dbapi, "connect", _fake_connect)
    port = _free_port()
    cfg = replace(_config("streamable-http", port), rate_limit_caller_burst=1)
    assert cfg.stateless_http, "the default"
    sink = InMemoryAudit()
    mcp, _ = build_server(cfg, audit=sink)
    provider = auth.JwksJwtAuth(
        cfg.jwks_url, cfg.oidc_issuer, cfg.oidc_audience, jwks_client=_FakeJwks()
    )
    app = build_asgi_app(cfg, mcp, auth_provider=provider, audit=sink)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)

    async def two_calls():
        http = create_mcp_http_client(headers={"Authorization": f"Bearer {_token('alice')}"})
        transport = streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=http)
        async with ModeClient(transport, mode=mode) as client:
            return [await client.call_tool("list_catalogs", {}) for _ in range(2)]

    try:
        ran, refused = anyio.run(two_calls)
    finally:
        server.should_exit = True
    assert ran.is_error is False and _error(refused)["kind"] == "rate_limited"
    call, refusal = [e.as_dict() for e in sink.events if e.as_dict().get("tool")]
    assert (call["event"], refusal["event"]) == ("tool_call", "refused")
    for line in (call, refusal):
        assert line["mcp_session"] == ""
        assert bool(line["mcp_client"]) is (mode == MODERN)
