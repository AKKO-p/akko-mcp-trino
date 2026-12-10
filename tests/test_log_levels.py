"""MCP_LOG_LEVEL and MCP_SDK_LOG_LEVEL: the audit is written whatever the level, its write
failures are counted, and no level writes a statement, a token or a value read."""

from __future__ import annotations

import io
import json
import logging

import pytest

from akko_mcp_trino import logs
from akko_mcp_trino.audit import AuditEvent, LoggingAudit
from akko_mcp_trino.config import LOG_LEVELS
from akko_mcp_trino.metrics import Metrics
from tests.tool_doubles import core_config

_NAMES = ("", "mcp", "mcp.audit", *logs.QUIET_LIBRARIES)


@pytest.fixture
def restored():
    """Every logger the tests touch, as it was."""
    saved = {}
    for name in _NAMES:
        log = logging.getLogger(name)
        saved[name] = (list(log.handlers), log.level, log.propagate)
    yield
    for name, (handlers, level, propagate) in saved.items():
        log = logging.getLogger(name)
        for handler in list(log.handlers):
            log.removeHandler(handler)
        for handler in handlers:
            log.addHandler(handler)
        log.setLevel(level)
        log.propagate = propagate


def _event() -> AuditEvent:
    return AuditEvent(request_id="r", tool="execute_query", subject="alice", ok=True)


@pytest.mark.parametrize("level", LOG_LEVELS)
def test_the_audit_is_written_whatever_the_level(restored, capsys, level):
    logs.configure_logging("json", getattr(logging, level))
    LoggingAudit().record(_event())
    logging.getLogger("akko_mcp_trino.anything").info("technical-info-line")
    err = capsys.readouterr().err
    audit = [json.loads(line) for line in err.splitlines() if '"mcp.audit"' in line]
    assert len(audit) == 1 and audit[0]["event"] == "tool_call"
    assert ("technical-info-line" in err) == (level in ("DEBUG", "INFO"))


def test_the_audit_does_not_reach_the_root_handler_twice(restored, capsys):
    logs.configure_logging("text", logging.DEBUG)
    LoggingAudit().record(_event())
    assert capsys.readouterr().err.count("mcp.audit") == 1


def test_the_sdk_loggers_follow_their_own_level_not_the_audits(restored):
    logs.configure_logging("text", logging.DEBUG, sdk_level=logging.WARNING)
    assert logging.getLogger("mcp.server.lowlevel").getEffectiveLevel() == logging.WARNING
    assert logging.getLogger("mcp.audit").getEffectiveLevel() == logging.INFO
    logs.configure_logging("text", logging.INFO, sdk_level=logging.DEBUG)
    assert logging.getLogger("mcp.server.lowlevel").getEffectiveLevel() == logging.DEBUG


@pytest.mark.parametrize("name", logs.QUIET_LIBRARIES)
def test_the_libraries_that_write_requests_stay_at_warning_even_in_debug(restored, name):
    logs.configure_logging("text", logging.DEBUG)
    assert logging.getLogger(name).getEffectiveLevel() == logging.WARNING
    logs.configure_logging("text", logging.ERROR)
    assert logging.getLogger(name).getEffectiveLevel() == logging.ERROR


def test_a_line_the_audit_fails_to_write_is_counted(restored, monkeypatch):
    metrics = Metrics()
    broken = io.StringIO()
    broken.close()  # writing to it raises
    monkeypatch.setattr(logging, "raiseExceptions", False)
    logs.configure_logging(
        "json", logging.INFO, on_audit_failure=metrics.audit_write_failures.inc, stream=broken
    )
    LoggingAudit().record(_event())
    assert metrics.registry.get_sample_value("mcp_trino_audit_write_failures_total") == 1


def test_a_line_not_written_without_a_counter_is_only_reported(monkeypatch):
    broken = io.StringIO()
    broken.close()
    monkeypatch.setattr(logging, "raiseExceptions", False)
    handler = logs.AuditHandler(broken)
    handler.handle(logging.makeLogRecord({"msg": "line"}))  # no counter: nothing raises


def test_the_levels_are_read_and_checked():
    assert core_config().log_level == "INFO" and core_config().sdk_log_level == "WARNING"
    assert any("MCP_LOG_LEVEL" in p for p in core_config(log_level="LOUD").problems())
    assert any("MCP_SDK_LOG_LEVEL" in p for p in core_config(sdk_log_level="x").problems())


def test_a_level_is_read_by_its_name_and_falls_back_otherwise():
    from akko_mcp_trino.__main__ import _level

    assert _level("DEBUG", logging.INFO) == logging.DEBUG
    assert _level("LOUD", logging.WARNING) == logging.WARNING


@pytest.mark.parametrize(
    "sdk, warned", [("WARNING", False), ("INFO", True), ("DEBUG", True), ("ERROR", False)]
)
def test_check_says_the_levels_and_what_a_low_sdk_level_writes(capsys, sdk, warned):
    from akko_mcp_trino.__main__ import check_config

    check_config(core_config(sdk_log_level=sdk, log_level="WARNING"))
    out = capsys.readouterr().out
    assert f"at warning, the MCP SDK's at {sdk.lower()}" in out
    assert ("statements included" in out) == warned
    assert "the audit's at every level" in out


@pytest.mark.parametrize("level", LOG_LEVELS)
def test_no_level_writes_a_statement_a_token_or_a_value_read(restored, capsys, monkeypatch, level):
    """A real call by the real MCP client, the logs configured as the server configures them:
    the statement, which the stand-in Trino also returns as a value, and the bearer token
    never reach stderr, at any level of the technical log."""
    import anyio
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared._httpx_utils import create_mcp_http_client

    import akko_mcp_trino.trino_client as tc
    from tests.test_integration_transports import _audited_server, _fake_connect, _token

    monkeypatch.setattr(tc.trino.dbapi, "connect", _fake_connect)
    logs.configure_logging("json", getattr(logging, level))
    canary, bearer = "SQL-CANARY-91c4", _token("alice")
    url, audit, server = _audited_server("streamable-http", True)
    headers = {"Authorization": f"Bearer {bearer}"}

    async def go():
        http = create_mcp_http_client(headers=headers)
        async with streamable_http_client(url, http_client=http) as (read, write, *_):
            async with ClientSession(read, write) as s:
                await s.initialize()
                reply = await s.call_tool("execute_query", {"sql": f"SELECT '{canary}' AS c"})
                assert canary in reply.content[0].text, "the value was read"

    try:
        anyio.run(go)
    finally:
        server.should_exit = True
    err = capsys.readouterr().err
    assert len(audit.events) == 1
    for secret in (canary, bearer, "eyJ"):
        assert secret not in err, f"{secret[:12]} in the log at {level}"
