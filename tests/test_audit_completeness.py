"""Every tool call leaves exactly one audit line, and every line is a line of the schema.

* A ``tools/call`` the MCP SDK refuses before any tool runs (an unknown tool, arguments the
  tool's signature refuses) leaves a ``refused`` line, ``unknown_tool`` or
  ``invalid_arguments``, and one cancelled before its tool ran a ``cancelled`` one; a call
  whose tool ran, or a guard refused, leaves no second one.
* A tool call refused before its tool ran names its request as a call's line does: the MCP
  client, the identity mode, the JSON-RPC id, the protocol revision, the session digest, the
  trace and the token id; the schema requires them on such a line.
* Every line names the server that wrote it (``server``), and the published schema declares
  every field the server writes, on every kind of line.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import anyio
import jsonschema
import pytest
from mcp import Client

from akko_mcp_trino.audit import (
    CORE_FIELDS,
    SERVER,
    TOOL_REFUSAL_FIELDS,
    InMemoryAudit,
    LoggingAudit,
    RefusalEvent,
    note,
    reset_current_mcp_client,
    reset_current_rpc,
    reset_current_trace,
    set_current_mcp_client,
    set_current_rpc,
    set_current_trace,
)
from akko_mcp_trino.auth import Principal
from akko_mcp_trino.execution import CallGate
from akko_mcp_trino.identity import reset_current_principal, set_current_principal
from akko_mcp_trino.lifecycle import start_fields
from akko_mcp_trino.metrics import Metrics
from akko_mcp_trino.server import build_server
from akko_mcp_trino.tools import (
    CANCELLED,
    INVALID_ARGUMENTS,
    UNKNOWN_TOOL,
    audited,
    mark_audited,
    unrun_calls,
)
from tests.tool_doubles import core_config

SCHEMA = json.loads(
    (Path(__file__).resolve().parent.parent / "docs" / "audit-schema-v2.json").read_text(
        encoding="utf-8"
    )
)
TRACE = ("4bf92f3577b34da6a3ce929d0e0e4736", "00f067aa0ba902b7", "client")


def _refusals(metrics: Metrics, reason: str) -> float | None:
    return metrics.registry.get_sample_value("mcp_trino_request_refusals_total", {"reason": reason})


# ---- a tools/call no tool ran for


def _served(calls: list[tuple[str, dict]]) -> tuple[InMemoryAudit, Metrics, list]:
    """``calls`` made by a real MCP client to a real server, in memory."""
    sink, metrics = InMemoryAudit(), Metrics()
    server, _ = build_server(core_config(), audit=sink, metrics=metrics)
    answers = []

    async def run() -> None:
        async with Client(server) as client:
            for name, arguments in calls:
                answers.append(await client.call_tool(name, arguments))

    anyio.run(run)
    return sink, metrics, answers


def test_a_call_the_sdk_refuses_before_any_tool_leaves_one_refused_line():
    sink, metrics, answers = _served(
        [
            ("execute_query", {"sql": 12345}),
            ("list_catalogs", {"offset": "abc"}),
            ("drop_everything\n" + "x" * 200, {}),
        ]
    )
    assert all(answer.is_error for answer in answers)
    lines = [event.as_dict() for event in sink.events]
    assert [(line["reason"], line["status"]) for line in lines] == [
        (INVALID_ARGUMENTS, 0),
        (INVALID_ARGUMENTS, 0),
        (UNKNOWN_TOOL, 0),
    ]
    assert [line["tool"] for line in lines] == [
        "execute_query",
        "list_catalogs",
        "drop_everything?" + "x" * 48,  # the client chose the name: printable, 64 at most
    ]
    for line in lines:
        assert line["event"] == "refused" and line["request_id"]
        assert line["rpc_id"] and line["protocol_version"] and line["mcp_client"]
        assert line["identity_mode"] == core_config().trino_identity_mode
        assert set(TOOL_REFUSAL_FIELDS) <= set(line)
    assert _refusals(metrics, INVALID_ARGUMENTS) == 2 and _refusals(metrics, UNKNOWN_TOOL) == 1


def test_a_call_whose_tool_ran_leaves_its_own_line_and_no_other():
    sink, metrics, answers = _served([("execute_query", {"sql": "DELETE FROM t"})])
    (line,) = [event.as_dict() for event in sink.events]
    assert line["event"] == "tool_call" and line["error"] == "read_only"
    assert _refusals(metrics, INVALID_ARGUMENTS) is None


def _ctx(method: str = "tools/call", params=None) -> SimpleNamespace:
    return SimpleNamespace(method=method, params=params)


def test_a_guard_that_wrote_its_refusal_leaves_no_second_line():
    sink = InMemoryAudit()
    watch = unrun_calls(sink, None, {"execute_query"})

    async def refused_by_a_guard(ctx):
        mark_audited()
        raise PermissionError("admission refused")

    with pytest.raises(PermissionError):
        anyio.run(watch, _ctx(params={"name": "execute_query"}), refused_by_a_guard)
    assert sink.events == []


def test_a_failure_before_any_tool_is_written_and_raised():
    sink = InMemoryAudit()
    watch = unrun_calls(sink, None, {"execute_query"}, "service")

    async def fails(ctx):
        raise ValueError("no tool ran")

    with pytest.raises(ValueError):
        anyio.run(watch, _ctx(params={"name": "execute_query"}), fails)
    (line,) = [event.as_dict() for event in sink.events]
    assert line["reason"] == INVALID_ARGUMENTS and line["identity_mode"] == "service"


def test_a_call_cancelled_before_its_tool_ran_leaves_one_cancelled_line():
    sink, metrics = InMemoryAudit(), Metrics()
    watch = unrun_calls(sink, metrics, {"execute_query"})

    async def gone(ctx):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        anyio.run(watch, _ctx(params={"name": "execute_query"}), gone)
    (line,) = [event.as_dict() for event in sink.events]
    assert (line["reason"], line["status"], line["tool"]) == (CANCELLED, 0, "execute_query")
    assert _refusals(metrics, CANCELLED) == 1


def test_a_call_cancelled_once_its_tool_ran_has_only_its_own_line():
    sink = InMemoryAudit()
    tool = audited(sink, lambda: "{}", name="quick")
    watch = unrun_calls(sink, None, {"quick"})

    async def ran_then_gone(ctx):
        await tool()
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        anyio.run(watch, _ctx(params={"name": "quick"}), ran_then_gone)
    (line,) = [event.as_dict() for event in sink.events]
    assert line["event"] == "tool_call", "never two lines for one call"


def test_any_other_method_and_a_name_that_is_no_text_pass_as_they_are():
    sink = InMemoryAudit()
    watch = unrun_calls(sink, None, ())

    async def answer(ctx):
        return "answered"

    assert anyio.run(watch, _ctx("tools/list"), answer) == "answered"
    assert sink.events == []
    anyio.run(watch, _ctx(params={"name": 3}), answer)
    anyio.run(watch, _ctx(params=None), answer)
    assert [event.tool for event in sink.events] == ["?", "?"]
    assert {event.reason for event in sink.events} == {UNKNOWN_TOOL}


def test_without_a_sink_the_refusal_is_counted_and_a_failing_sink_is_said(caplog):
    metrics = Metrics()

    async def answer(ctx):
        return "answered"

    anyio.run(unrun_calls(None, metrics, ()), _ctx(params={"name": "x"}), answer)
    assert _refusals(metrics, UNKNOWN_TOOL) == 1

    class _Broken:
        def record(self, event):
            raise OSError("disk full")

    with caplog.at_level(logging.ERROR, logger="akko_mcp_trino.tools"):
        out = anyio.run(unrun_calls(_Broken(), None, ()), _ctx(params={"name": "x"}), answer)
    assert out == "answered"
    assert "refused tool call was not written: OSError" in caplog.text


# ---- a tool call refused before its tool ran names its request


def test_a_call_the_gate_refuses_names_its_request_and_its_trace():
    sink = InMemoryAudit()
    gate = CallGate(1, caller_per_minute=60, caller_burst=1)

    async def twice() -> None:
        await tool()
        await tool()

    tool = audited(sink, lambda: "{}", name="quick", gate=gate, identity_mode="impersonation")
    tokens = (
        set_current_principal(Principal(subject="alice", client_id="desk", token_id="jti-1")),
        set_current_rpc("2026-07-28", 9),
        set_current_trace(*TRACE),
        set_current_mcp_client("agent/1.0"),
    )
    try:
        anyio.run(twice)
    finally:
        reset_current_mcp_client(tokens[3])
        reset_current_trace(tokens[2])
        reset_current_rpc(tokens[1])
        reset_current_principal(tokens[0])
    refused = sink.events[-1].as_dict()
    assert refused["reason"] == "rate_limited" and refused["tool"] == "quick"
    assert (refused["protocol_version"], refused["rpc_id"]) == ("2026-07-28", "9")
    assert (refused["trace_id"], refused["parent_span_id"], refused["trace_origin"]) == TRACE
    assert (refused["mcp_client"], refused["identity_mode"], refused["token_id"]) == (
        "agent/1.0",
        "impersonation",
        "jti-1",
    )
    assert list(refused)[-len(TOOL_REFUSAL_FIELDS) - 1 :] == ["tool", *TOOL_REFUSAL_FIELDS]


def test_the_line_that_counts_refusals_names_no_request():
    lines: list[dict] = []

    class _Keep(logging.Handler):
        def emit(self, record):
            lines.append(json.loads(record.getMessage()))

    log = logging.getLogger("audit-completeness-repeated")
    log.handlers[:] = [_Keep()]
    log.propagate = False
    log.setLevel(logging.INFO)
    audit = LoggingAudit(log, refusals_per_minute=1)
    for rpc_id in ("1", "2", "3"):
        audit.record(
            RefusalEvent(
                request_id=f"r{rpc_id}",
                reason="busy",
                status=0,
                subject="alice",
                tool="quick",
                rpc_id=rpc_id,
                trace_id=TRACE[0],
            )
        )
    audit.stop("signal")
    summary = lines[1]
    assert summary["repeated"] == 2
    for key in ("tool", *TOOL_REFUSAL_FIELDS):
        assert key not in summary, key


# ---- every line names its server, and the schema declares every field written


def _written(tmp: str) -> list[dict]:
    """A line of every kind the server writes: start, call, refusals (at the door, by the
    gate, by the SDK), a cut line, the line that counts refusals, and the stop."""
    lines: list[dict] = []

    class _Keep(logging.Handler):
        def emit(self, record):
            lines.append(json.loads(record.getMessage()))

    log = logging.getLogger(f"audit-completeness-{tmp}")
    log.handlers[:] = [_Keep()]
    log.propagate = False
    log.setLevel(logging.INFO)
    audit = LoggingAudit(log, transport="streamable-http", refusals_per_minute=1)
    audit.start(start_fields(core_config(), ["execute_query"]))
    server, _ = build_server(core_config(), audit=audit)

    async def run() -> None:
        async with Client(server) as client:
            await client.call_tool("execute_query", {"sql": "DELETE FROM t"})
            await client.call_tool("execute_query", {"sql": 1})
            await client.call_tool("nothing_here", {})

    anyio.run(run)
    audit.record(RefusalEvent(request_id="r", reason="missing_token", status=401))
    for address in ("198.51.100.7", "198.51.100.8"):  # past the limit: counted, not written
        audit.record(
            RefusalEvent(request_id="r", reason="busy", status=0, client_ip=address, tool="t")
        )

    def wide() -> str:
        note(tables=[f"t{n}" for n in range(5000)])  # cut to the bound
        return "{}"

    anyio.run(audited(audit, wide, name="wide", max_names=10000))
    audit.stop("signal")
    return lines


def test_every_line_names_its_server_and_every_field_written_is_declared():
    lines = _written("all")
    events = {line["event"] for line in lines}
    assert events == {"server_start", "tool_call", "refused", "server_stop"}
    assert any(line.get("line_cut") for line in lines)
    assert any("repeated" in line for line in lines)
    declared = set(SCHEMA["properties"])
    for line in lines:
        assert line["server"] == SERVER == "akko-mcp-trino"
        assert set(line) <= declared, set(line) - declared
        jsonschema.Draft202012Validator(SCHEMA).validate(line)
    assert {"server", "audit_version", "instance", "seq", "transport"} <= set(SCHEMA["required"])
    assert CORE_FIELDS <= declared


def test_a_line_without_its_server_is_no_line_of_the_schema():
    line = next(line for line in _written("missing") if line["event"] == "tool_call")
    del line["server"]
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.Draft202012Validator(SCHEMA).validate(line)


@pytest.mark.parametrize("field", TOOL_REFUSAL_FIELDS)
def test_a_refused_tool_call_without_a_field_of_its_request_is_no_line_of_the_schema(field):
    lines = _written(f"refused-{field}")
    line = next(line for line in lines if line["event"] == "refused" and "tool" in line)
    jsonschema.Draft202012Validator(SCHEMA).validate(line)
    del line[field]
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.Draft202012Validator(SCHEMA).validate(line)
    door = next(line for line in lines if line["event"] == "refused" and "tool" not in line)
    jsonschema.Draft202012Validator(SCHEMA).validate(door)  # a refusal at the door names none
