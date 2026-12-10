"""The metrics of the tool calls and of the audit (docs/en/operations.md, Health and metrics):
counted from the audit lines, with labels from bounded sets only."""

from __future__ import annotations

import logging

import pytest

from akko_mcp_trino.audit import AuditEvent, CallTimeout, LoggingAudit, RefusalEvent
from akko_mcp_trino.metrics import (
    AUDIT_EVENTS,
    OUTCOMES,
    ROW_BUCKETS,
    TOOL_CALL_SECONDS_BUCKETS,
    Metrics,
)
from akko_mcp_trino.tools import CANCELLED


def _sample(metrics: Metrics, name: str, **labels: str) -> float:
    return metrics.registry.get_sample_value(name, labels) or 0.0


def _audit(metrics: Metrics) -> LoggingAudit:
    log = logging.getLogger("call-metrics-test")
    log.propagate = False
    return LoggingAudit(log, metrics=metrics)


def _call(tool: str = "execute_query", **keywords) -> AuditEvent:
    fields = {"request_id": "r", "tool": tool, "subject": "alice", "ok": True}
    return AuditEvent(**{**fields, **keywords})


@pytest.mark.parametrize(
    "error, outcome",
    [
        ("", "ok"),
        ("USER_ERROR:PERMISSION_DENIED", "error"),
        ("tool_error", "error"),
        (CallTimeout.__name__, "timeout"),
        (CANCELLED, "cancelled"),
    ],
)
def test_each_call_counts_once_by_its_tool_and_outcome(error, outcome):
    metrics = Metrics()
    metrics.known_tools(["execute_query"])
    _audit(metrics).record(_call(ok=not error, error=error))
    assert (
        _sample(metrics, "mcp_trino_tool_calls_total", tool="execute_query", outcome=outcome) == 1
    )
    assert outcome in OUTCOMES


def test_a_tool_call_refused_by_the_limits_counts_as_refused():
    metrics = Metrics()
    metrics.known_tools(["execute_query"])
    audit = _audit(metrics)
    audit.record(RefusalEvent(request_id="r", reason="busy", status=0, tool="execute_query"))
    audit.record(RefusalEvent(request_id="r", reason="missing_token", status=401))
    assert (
        _sample(metrics, "mcp_trino_tool_calls_total", tool="execute_query", outcome="refused") == 1
    )
    assert _sample(metrics, "mcp_trino_audit_lines_total", event="refused") == 2


def test_a_tool_not_known_at_start_is_counted_as_other():
    metrics = Metrics()
    metrics.known_tools(["execute_query"])
    _audit(metrics).record(_call(tool="made_up_" + "x" * 50))
    assert _sample(metrics, "mcp_trino_tool_calls_total", tool="other", outcome="ok") == 1


def test_duration_and_rows_are_observed_by_tool():
    metrics = Metrics()
    metrics.known_tools(["execute_query"])
    _audit(metrics).record(_call(duration_ms=1500, rows=42))
    count = _sample(metrics, "mcp_trino_tool_call_duration_seconds_count", tool="execute_query")
    total = _sample(metrics, "mcp_trino_tool_call_duration_seconds_sum", tool="execute_query")
    assert (count, total) == (1, 1.5)
    assert _sample(metrics, "mcp_trino_tool_call_rows_bucket", tool="execute_query", le="10.0") == 0
    assert (
        _sample(metrics, "mcp_trino_tool_call_rows_bucket", tool="execute_query", le="100.0") == 1
    )


def test_the_buckets_are_those_of_the_design():
    assert TOOL_CALL_SECONDS_BUCKETS[0] == 0.01 and TOOL_CALL_SECONDS_BUCKETS[-1] == 300
    assert ROW_BUCKETS == (1, 10, 100, 1000, 10000)


def test_every_audit_line_is_counted_by_its_event_start_and_stop_included():
    metrics = Metrics()
    audit = _audit(metrics)
    audit.start({"version": "x"})
    audit.record(_call())
    audit.stop("signal")
    for event in ("server_start", "tool_call", "server_stop"):
        assert _sample(metrics, "mcp_trino_audit_lines_total", event=event) == 1
    assert set(AUDIT_EVENTS) == {"tool_call", "refused", "server_start", "server_stop"}


def test_build_info_names_the_version_the_mode_and_the_transport():
    metrics = Metrics()
    metrics.built("0.10.0", "jwt", "streamable-http")
    labels = {"version": "0.10.0", "identity_mode": "jwt", "transport": "streamable-http"}
    assert _sample(metrics, "mcp_trino_build_info", **labels) == 1


def test_no_label_names_a_caller_an_application_or_a_table():
    body = Metrics().render()[0].decode()
    for word in ("subject", "client_id", "table", "user", "query_id"):
        assert f'{word}="' not in body


def test_a_line_that_is_not_an_audit_event_is_not_counted():
    metrics = Metrics()
    metrics.audited({"event": "not_an_event", "tool": "execute_query"})
    assert all(
        _sample(metrics, "mcp_trino_audit_lines_total", event=event) == 0 for event in AUDIT_EVENTS
    )


def test_a_call_without_a_duration_counts_but_is_not_timed():
    metrics = Metrics()
    metrics.known_tools(["execute_query"])
    metrics.audited({"event": "tool_call", "tool": "execute_query", "ok": True, "error": ""})
    assert _sample(metrics, "mcp_trino_tool_calls_total", tool="execute_query", outcome="ok") == 1
    assert _sample(metrics, "mcp_trino_tool_call_duration_seconds_count", tool="execute_query") == 0
