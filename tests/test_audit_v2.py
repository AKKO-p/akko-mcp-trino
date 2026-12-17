"""The audit line of 0.10.0 (version 2): what the call did in the core, numbered, bounded.

Each guarantee has a test here that fails when it is taken away:

* the fields of 0.9 keep their names, types and order; the new ones come after them;
* every line of a process carries ``audit_version``, ``instance`` and a ``seq`` without gaps,
  in the order the lines are written, whatever the calls at once;
* a line never exceeds ``MAX_LINE_BYTES``: names are dropped from the end, counted, and
  ``line_cut`` says so; a value is never cut in two;
* the MCP session is written as a digest, never as the id;
* the protocol revision and the JSON-RPC id are those the client declared, bounded;
* no SQL, no token and no value read reaches the line, whatever the call;
* the published JSON schema accepts the lines the server writes and names every field.
"""

from __future__ import annotations

import io
import json
import logging
import re
import threading
from pathlib import Path
from types import SimpleNamespace

import anyio
import jsonschema
import pytest
from starlette.testclient import TestClient

from akko_mcp_trino.audit import (
    AUDIT_VERSION,
    CORE_FIELDS,
    MAX_LINE_BYTES,
    AuditEvent,
    InMemoryAudit,
    LoggingAudit,
    RefusalEvent,
    bounded_line,
    current_mcp_session,
    current_rpc,
    reset_current_mcp_session,
    reset_current_rpc,
    rpc_label,
    session_digest,
    set_current_mcp_session,
    set_current_rpc,
)
from akko_mcp_trino.auth import Principal
from akko_mcp_trino.identity import reset_current_principal, set_current_principal
from akko_mcp_trino.logs import JsonFormatter
from akko_mcp_trino.middleware import AuthIdentityMiddleware, session_id_of
from akko_mcp_trino.server import bind_mcp_client
from akko_mcp_trino.tools import register_query_tools
from tests.tool_doubles import FakeMCP, in_request

SCHEMA = json.loads(
    (Path(__file__).resolve().parent.parent / "docs" / "audit-schema-v2.json").read_text(
        encoding="utf-8"
    )
)
# The fields of a call's line in 0.9.0, in their order: 0.10.0 keeps them all, first.
FIELDS_0_9 = [
    "ts",
    "event",
    "request_id",
    "tool",
    "subject",
    "client_id",
    "mcp_client",
    "client_ip",
    "identity_mode",
    "trino_user",
    "ok",
    "error",
    "duration_ms",
    "query_ids",
]
FIELDS_0_10 = [
    "protocol_version",
    "rpc_id",
    "mcp_session",
    "trace_id",
    "parent_span_id",
    "trace_origin",
    "token_id",
    "sql_sha256",
    "tables",
    "rows",
    "truncated",
    "metadata_served",
]
STAMP = ["audit_version", "instance", "seq", "transport", "server"]
# A made-up token, built from its parts so that a secret scanner does not take it for one.
TOKEN = ".".join(("eyJhbGciOiJSUzI1NiJ9", "eyJzdWIiOiJjYW5hcnkifQ", "Y2FuYXJ5"))


class _Lines(logging.Handler):
    """Keeps the messages of a logger, in the order they were written."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


def _sink(name: str, **keywords) -> tuple[LoggingAudit, _Lines]:
    log = logging.getLogger(name)
    log.handlers[:] = []
    log.propagate = False
    log.setLevel(logging.INFO)
    lines = _Lines()
    log.addHandler(lines)
    return LoggingAudit(log, **keywords), lines


def _event(**over) -> AuditEvent:
    base = dict(request_id="r", tool="execute_query", subject="alice", ok=True)
    base.update(over)
    return AuditEvent(**base)


class _Trino:
    """Answers every statement with one row holding the canary value."""

    def __init__(self, value: str) -> None:
        self.value = value
        self.statements: list[str] = []

    def query(self, sql, user=None, params=None, **keywords):
        self.statements.append(sql)
        return {"columns": ["c"], "rows": [[self.value]], "row_count": 1, "truncated": False}


# ---- the fields


def test_the_fields_of_0_9_come_first_in_their_order_then_those_of_0_10():
    audit, lines = _sink("audit-v2-order", transport="streamable-http")
    audit.record(_event())
    line = json.loads(lines.lines[0])
    assert list(line) == FIELDS_0_9 + FIELDS_0_10 + STAMP
    assert (line["audit_version"], line["seq"], line["transport"]) == (2, 1, "streamable-http")
    assert AUDIT_VERSION == 2


def test_a_tool_call_writes_what_it_did_and_the_request_as_the_client_declared_it():
    inner = InMemoryAudit()
    mcp, trino = FakeMCP(), _Trino("1")
    register_query_tools(mcp, trino, audit=inner)
    rpc = set_current_rpc("2025-11-25", 7)
    session = set_current_mcp_session("a-session-id-the-transport-gave")
    try:
        in_request(lambda: mcp.tools["execute_query"]("SELECT * FROM tpch.tiny.nation"))
    finally:
        reset_current_mcp_session(session)
        reset_current_rpc(rpc)
    line = inner.events[0].as_dict()
    assert (line["protocol_version"], line["rpc_id"]) == ("2025-11-25", "7")
    assert line["mcp_session"] == session_digest("a-session-id-the-transport-gave")
    assert (line["token_id"], line["tables"], line["rows"]) == ("jti-9", ["tpch.tiny.nation"], 1)
    assert len(line["sql_sha256"]) == 64
    assert "a-session-id" not in json.dumps(line)


def test_the_stamp_and_the_bound_flag_are_the_cores_an_extension_never_writes_them():
    audit, lines = _sink("audit-v2-forged")
    audit.record(_event(extra={"seq": 99, "instance": "forged", "line_cut": True, "agent": "x"}))
    line = json.loads(lines.lines[0])
    assert (line["seq"], line["agent"], line["extra_dropped"]) == (1, "x", 3)
    assert line["instance"] != "forged" and "line_cut" not in line
    assert {"audit_version", "instance", "seq", "transport", "line_cut"} <= CORE_FIELDS


# ---- numbered lines


def test_every_line_of_a_sink_is_numbered_from_1_under_one_instance():
    audit, lines = _sink("audit-v2-seq")
    assert audit.last_seq == 0
    audit.record(_event())
    audit.record(RefusalEvent(request_id="r2", reason="missing_token", status=401))
    audit.record(_event(ok=False, error="read_only"))
    docs = [json.loads(text) for text in lines.lines]
    assert [d["seq"] for d in docs] == [1, 2, 3] and audit.last_seq == 3
    assert {d["instance"] for d in docs} == {audit.instance}
    assert re.fullmatch(r"[0-9a-f]{12}", audit.instance)
    assert [d["event"] for d in docs] == ["tool_call", "refused", "tool_call"]


def test_two_processes_draw_two_instances():
    assert LoggingAudit().instance != LoggingAudit().instance


def test_the_sequence_has_no_gap_and_is_written_in_order_under_64_calls_at_once():
    audit, lines = _sink("audit-v2-threads")
    start = threading.Barrier(64)

    def call(n: int) -> None:
        start.wait()
        for _ in range(10):
            audit.record(_event(request_id=f"r{n}"))

    threads = [threading.Thread(target=call, args=(n,)) for n in range(64)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert [json.loads(text)["seq"] for text in lines.lines] == list(range(1, 641))


def test_a_line_the_handler_failed_to_write_leaves_a_gap_in_the_sequence():
    """A line lost leaves its number behind: the store sees the gap."""

    class _Flaky(_Lines):
        def emit(self, record):  # what a stream handler does on a failed write: say it, go on
            if '"request_id":"lost"' in record.getMessage():
                return
            super().emit(record)

    log = logging.getLogger("audit-v2-gap")
    log.handlers[:] = []
    log.propagate = False
    log.setLevel(logging.INFO)
    flaky = _Flaky()
    log.addHandler(flaky)
    audit = LoggingAudit(log)
    for rid in ("a", "lost", "b"):
        audit.record(_event(request_id=rid))
    assert [json.loads(text)["seq"] for text in flaky.lines] == [1, 3]


# ---- the bound of a line


def test_a_line_with_a_thousand_names_a_list_stays_within_the_bound():
    tables = tuple(f"catalog_{n:04d}.schema_name.a_table_with_a_long_name" for n in range(1000))
    queries = tuple(f"20261209_101500_{n:05d}_abcde" for n in range(1000))
    audit, lines = _sink("audit-v2-bound-1000")
    audit.record(_event(tables=tables, query_ids=queries, metadata_served=tables))
    text = lines.lines[0]
    line = json.loads(text)
    assert (
        len(text.encode("utf-8"))
        <= MAX_LINE_BYTES
        < len(json.dumps(_event(tables=tables, query_ids=queries).as_dict()))
    )
    assert (line["metadata_served"], line["tables"]) == ([], [])
    assert line["query_ids"] == list(queries[: len(line["query_ids"])])
    assert len(line["query_ids"]) + line["query_ids_cut"] == 1000


def test_the_served_descriptions_go_first_then_the_tables_and_the_query_ids_last():
    tables = tuple(f"catalog_{n:04d}.schema_name.a_table_with_a_long_name" for n in range(1000))
    queries = tuple(f"20261209_101500_{n:05d}_abcde" for n in range(300))
    served = tuple(f"catalog_{n:04d}.schema_name.described" for n in range(1000))
    audit, lines = _sink("audit-v2-bound")
    audit.record(_event(tables=tables, query_ids=queries, metadata_served=served))
    text = lines.lines[0]
    line = json.loads(text)
    assert len(text.encode("utf-8")) <= MAX_LINE_BYTES
    assert line["line_cut"] is True
    # The served descriptions go first, then the tables; the ids of Trino's queries last.
    assert line["metadata_served"] == [] and line["metadata_served_cut"] == 1000
    assert line["tables"] == list(tables[: len(line["tables"])])
    assert len(line["tables"]) + line["tables_cut"] == 1000
    assert line["query_ids"] == list(queries) and "query_ids_cut" not in line
    assert list(line)[-1] == "line_cut"


def test_a_line_within_the_bound_is_left_as_it_is():
    line = _event(tables=("a.b.c",)).as_dict()
    assert bounded_line(line) is line
    assert "line_cut" not in line


def test_a_cut_adds_to_what_the_record_already_cut_and_never_splits_a_name():
    line = _event(tables=tuple(f"t{n:05d}" for n in range(3000)), tables_cut=5).as_dict()
    kept = bounded_line(line, 2000)
    assert all(re.fullmatch(r"t\d{5}", name) for name in kept["tables"])
    assert kept["tables_cut"] == 5 + 3000 - len(kept["tables"])
    assert len(json.dumps(kept, separators=(",", ":")).encode()) <= 2000
    assert len(line["tables"]) == 3000, "the event's own line is not changed"


def test_the_ids_of_trinos_queries_go_only_when_the_rest_was_not_enough():
    line = _event(
        query_ids=tuple(f"q{n:05d}" for n in range(3000)), tables=("a",), metadata_served=("b",)
    ).as_dict()
    kept = bounded_line(line, 2000)
    assert (kept["tables"], kept["metadata_served"]) == ([], [])
    assert (kept["tables_cut"], kept["metadata_served_cut"]) == (1, 1)
    assert 0 < len(kept["query_ids"]) < 3000
    assert kept["query_ids_cut"] == 3000 - len(kept["query_ids"])


def test_a_line_long_for_another_reason_keeps_its_fields_with_its_lists_emptied():
    line = _event(extra={"note": "x" * 5000}, tables=("a.b.c",)).as_dict()
    kept = bounded_line(line, 2000)
    assert kept["note"] == "x" * 5000 and kept["tables"] == [] and kept["line_cut"] is True


# ---- the MCP session, the revision and the JSON-RPC id


def test_a_session_is_written_as_a_digest_stable_and_never_the_id():
    digest = session_digest("9b1c3f0e2a6d4c8b")
    assert re.fullmatch(r"[0-9a-f]{16}", digest)
    assert digest == session_digest("9b1c3f0e2a6d4c8b") != session_digest("another")
    assert "9b1c3f0e2a6d4c8b" not in digest
    assert session_digest("") == ""


@pytest.mark.parametrize(
    "scope, headers, sent",
    [
        ({}, {"mcp-session-id": "s-1"}, "s-1"),
        ({"query_string": b"session_id=abc123"}, {}, "abc123"),
        ({"query_string": b"other=1"}, {}, ""),
        ({}, {}, ""),
    ],
)
def test_the_session_a_request_names_is_its_header_or_its_sse_query(scope, headers, sent):
    assert session_id_of(scope, headers) == sent


def test_the_door_binds_the_digest_of_the_session_for_the_tools():
    seen = []

    async def app(scope, receive, send):
        seen.append(current_mcp_session())
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    client = TestClient(AuthIdentityMiddleware(app))
    client.post("/mcp", headers={"Mcp-Session-Id": "the-session"})
    client.post("/messages/?session_id=sse-session")
    client.post("/mcp")
    assert seen == [session_digest("the-session"), session_digest("sse-session"), ""]
    assert current_mcp_session() == ""


@pytest.mark.parametrize(
    "value, kept",
    [
        (7, "7"),
        ("call-1", "call-1"),
        (None, ""),
        (True, ""),
        ("é\x00", "??"),
        ("x" * 100, "x" * 64),
    ],
)
def test_a_json_rpc_id_is_kept_as_printable_text_within_its_bound(value, kept):
    assert rpc_label(value) == kept


def test_the_middleware_binds_the_revision_and_the_id_of_the_request():
    seen = []

    async def call_next(ctx):
        seen.append(current_rpc())
        return "done"

    request = SimpleNamespace(protocol_version="2026-07-28", request_id=42)
    long = SimpleNamespace(protocol_version="2026-07-28-and-much-more", request_id="a\nb")
    assert anyio.run(bind_mcp_client, request, call_next) == "done"
    anyio.run(bind_mcp_client, long, call_next)
    anyio.run(bind_mcp_client, SimpleNamespace(), call_next)
    assert seen == [("2026-07-28", "42"), ("2026-07-28-and-m", "a?b"), ("", "")]
    assert current_rpc() == ("", "")


# ---- nothing read reaches the line


def test_no_sql_no_token_and_no_value_read_reaches_the_line():
    canary_sql = "SELECT name FROM tpch.tiny.nation WHERE comment = 'canary-sql-6f1e'"
    canary_value = "canary-value-91b2"
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    audit, _ = _sink("audit-v2-canary")
    logging.getLogger("audit-v2-canary").addHandler(handler)
    mcp = FakeMCP()
    register_query_tools(mcp, _Trino(canary_value), audit=audit)
    token = set_current_principal(Principal(subject="alice", token_id="jti-canary"))
    try:
        out = mcp.tools["execute_query"](canary_sql)
    finally:
        reset_current_principal(token)
    assert canary_value in out, "the agent receives the value"
    written = stream.getvalue()
    assert "jti-canary" in written
    for secret in ("canary-sql-6f1e", "SELECT", canary_value, TOKEN, "eyJ"):
        assert secret not in written


# ---- the published schema


def _validate(line: dict) -> None:
    jsonschema.Draft202012Validator(SCHEMA).validate(line)


def test_the_schema_accepts_the_lines_the_server_writes_in_both_formats():
    audit, lines = _sink("audit-v2-schema", transport="stdio")
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logging.getLogger("audit-v2-schema").addHandler(handler)
    inner_mcp = FakeMCP()
    register_query_tools(inner_mcp, _Trino("1"), audit=audit)
    in_request(lambda: inner_mcp.tools["execute_query"]("SELECT 1"))
    audit.record(RefusalEvent(request_id="r", reason="missing_token", status=401))
    audit.record(_event(tables=tuple(f"t{n}" for n in range(5000))))
    for text in lines.lines + stream.getvalue().splitlines():
        _validate(json.loads(text))
    assert json.loads(lines.lines[-1])["line_cut"] is True


def test_the_schema_names_every_field_of_the_core_and_requires_the_numbering():
    assert CORE_FIELDS <= set(SCHEMA["properties"])
    assert {"audit_version", "instance", "seq", "transport"} <= set(SCHEMA["required"])


@pytest.mark.parametrize("forbidden", ["sql", "query", "token", "authorization", "arguments"])
def test_the_schema_refuses_a_line_that_carries_the_sql_a_token_or_the_arguments(forbidden):
    audit, lines = _sink("audit-v2-forbidden")
    audit.record(_event(extra={forbidden: "x"}))
    with pytest.raises(jsonschema.ValidationError):
        _validate(json.loads(lines.lines[0]))
