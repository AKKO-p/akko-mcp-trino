"""Prometheus metrics, injectable with an isolated registry so they are testable.

Counts Trino queries, errors and latency, the reads of the context sources, the requests
refused before any tool ran (by the door, or by the server's limits on tool calls), the tool
calls in flight and the readiness probes; the tool calls by tool and outcome, their duration
and rows, and the audit's lines and write failures, read from the audit lines themselves
(`Metrics.audited`); exposed on /metrics by the health app.
A label names a source, a status, a cache result, a refusal reason, a readiness code, a tool
known at start, an outcome or an audit event, from a bounded set, never an object, a caller,
an application, a table or a value. The readiness probe's own queries are not
counted as queries.
A dedicated `CollectorRegistry` avoids global state shared across instances and tests.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

from .audit import REFUSED, SERVER_START, SERVER_STOP, TOOL_CALL, CallTimeout

# The buckets of a tool call's duration: those the OpenTelemetry semantic conventions for MCP
# advise for the server's operations, in seconds.
TOOL_CALL_SECONDS_BUCKETS = (0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 30, 60, 120, 300)
ROW_BUCKETS = (1, 10, 100, 1000, 10000)
# How a tool call ended: answered, failed, out of its time budget, cancelled by its client,
# refused by the server's limits.
OUTCOMES = ("ok", "error", "timeout", "cancelled", "refused")
AUDIT_EVENTS = (TOOL_CALL, REFUSED, SERVER_START, SERVER_STOP)
# The error the audit line of a call cancelled by its client names (tools.CANCELLED).
_CANCELLED = "cancelled"
# The label of a tool the server did not expose at start.
OTHER_TOOL = "other"


def outcome(line: Mapping[str, Any]) -> str:
    """How the call of an audit line ended, one of `OUTCOMES`."""
    if line.get("event") == REFUSED:
        return "refused"
    error = line.get("error") or ""
    if not error and line.get("ok", True):
        return "ok"
    if error == CallTimeout.__name__:
        return "timeout"
    return "cancelled" if error == _CANCELLED else "error"


class Metrics:
    """Query and context counters, latency histograms and gauges on an isolated registry."""

    def __init__(self, registry: CollectorRegistry | None = None) -> None:
        """Create the collectors on ``registry``, or on a fresh one."""
        self.registry = registry or CollectorRegistry()
        self.queries = Counter(
            "mcp_trino_queries_total", "Trino queries executed", registry=self.registry
        )
        self.errors = Counter(
            "mcp_trino_query_errors_total", "Trino queries that failed", registry=self.registry
        )
        self.duration = Histogram(
            "mcp_trino_query_duration_seconds", "Trino query latency", registry=self.registry
        )
        self.context_calls = Counter(
            "mcp_trino_context_calls_total",
            "Calls to a context source",
            ["provider"],
            registry=self.registry,
        )
        self.context_errors = Counter(
            "mcp_trino_context_errors_total",
            "Context reads that did not end well, by status",
            ["provider", "status"],
            registry=self.registry,
        )
        self.context_duration = Histogram(
            "mcp_trino_context_call_duration_seconds",
            "Context source call latency",
            ["provider"],
            registry=self.registry,
        )
        self.context_cache = Counter(
            "mcp_trino_context_cache_lookups_total",
            "Context cache lookups, by result (hit or miss)",
            ["provider", "result"],
            registry=self.registry,
        )
        self.context_cache_bytes = Gauge(
            "mcp_trino_context_cache_bytes",
            "Length of the JSON form of the entries a context source caches "
            "(memory is about 3 to 4 times that)",
            ["provider"],
            registry=self.registry,
        )
        self.context_breaker_open = Gauge(
            "mcp_trino_context_breaker_open",
            "1 while the breaker of a context source is open",
            ["provider"],
            registry=self.registry,
        )

        self.sql_refusals = Counter(
            "mcp_trino_sql_refusals_total",
            "Agent statements refused before Trino by a bound or a parse worker, by reason "
            "(too_long, too_nested, caller_busy, no_worker, deadline: a parse cut by the "
            "deadline, worker_failed)",
            ["reason"],
            registry=self.registry,
        )

        self.jwks_fetches = Counter(
            "mcp_trino_jwks_fetches_total",
            "Reads of the identity provider's JWKS, by result (ok or failed)",
            ["result"],
            registry=self.registry,
        )
        self.jwks_up = Gauge(
            "mcp_trino_jwks_up",
            "1 when the last read of the identity provider's JWKS succeeded, 0 when it failed",
            registry=self.registry,
        )
        self.refusals = Counter(
            "mcp_trino_request_refusals_total",
            "Requests refused before any tool ran, by reason (the audit line's reason: "
            "missing_token, invalid_token, wrong_audience, client_not_allowed, "
            "insufficient_scope, host_not_allowed, payload_too_large, session_invalid...; "
            "request_header_timeout for a connection closed without a complete request; "
            "busy, caller_busy and rate_limited for a tool call the server's limits refused)",
            ["reason"],
            registry=self.registry,
        )
        self.calls_in_flight = Gauge(
            "mcp_trino_tool_calls_in_flight",
            "Tool calls running in this process (MCP_MAX_CONCURRENT_CALLS at most), threads "
            "still ending after their answer included",
            registry=self.registry,
        )
        self.trace_context_invalid = Counter(
            "mcp_trino_trace_context_invalid_total",
            "W3C traceparent values ignored because they are not valid (in a request's _meta, "
            "or in the header of a trusted proxy)",
            registry=self.registry,
        )
        self.ready_checks = Counter(
            "mcp_trino_ready_checks_total",
            "Readiness probes (/ready), by result: ready, or the code of the reason",
            ["result"],
            registry=self.registry,
        )

        self.tool_calls = Counter(
            "mcp_trino_tool_calls_total",
            "Tool calls, by tool (other for a tool not exposed at start) and outcome (ok, error, "
            "timeout, cancelled, refused by the server's limits)",
            ["tool", "outcome"],
            registry=self.registry,
        )
        self.tool_call_duration = Histogram(
            "mcp_trino_tool_call_duration_seconds",
            "Duration of a tool call, by tool",
            ["tool"],
            buckets=TOOL_CALL_SECONDS_BUCKETS,
            registry=self.registry,
        )
        self.tool_call_rows = Histogram(
            "mcp_trino_tool_call_rows",
            "Rows a tool call returned, by tool, when it returned rows",
            ["tool"],
            buckets=ROW_BUCKETS,
            registry=self.registry,
        )
        self.audit_lines = Counter(
            "mcp_trino_audit_lines_total",
            "Audit lines written, by event (tool_call, refused, server_start, server_stop)",
            ["event"],
            registry=self.registry,
        )
        self.audit_write_failures = Counter(
            "mcp_trino_audit_write_failures_total",
            "Audit lines whose first write to stderr failed (tried again until written)",
            registry=self.registry,
        )
        self.audit_lines_dropped = Counter(
            "mcp_trino_audit_lines_dropped_total",
            "Audit lines lost because stderr was not read and the queue of lines was full",
            registry=self.registry,
        )
        self.audit_stalled = Gauge(
            "mcp_trino_audit_stalled",
            "1 while the audit cannot be written to stderr (a write fails or waits), else 0",
            registry=self.registry,
        )
        self.build_info = Gauge(
            "mcp_trino_build_info",
            "1, labelled with the server's version, identity mode and transport",
            ["version", "identity_mode", "transport"],
            registry=self.registry,
        )
        self._tools: frozenset[str] = frozenset()

    def known_tools(self, names: Iterable[str]) -> None:
        """The tools the server exposes: the only values of the ``tool`` label besides
        ``other``."""
        self._tools = frozenset(names)

    def built(self, version: str, identity_mode: str, transport: str) -> None:
        """Set ``mcp_trino_build_info`` for this process."""
        self.build_info.labels(
            version=version, identity_mode=identity_mode, transport=transport
        ).set(1)

    def audited(self, line: Mapping[str, Any]) -> None:
        """Count an audit line the server wrote and, for a tool call, a call refused by the
        limits included, its tool, outcome, duration and rows."""
        event = line.get("event")
        if event not in AUDIT_EVENTS:
            return
        self.audit_lines.labels(event=event).inc()
        self._called(line)

    def held(self, line: Mapping[str, Any]) -> None:
        """Count the tool call of a refusal the audit counts without writing its line."""
        self._called(line)

    def _called(self, line: Mapping[str, Any]) -> None:
        event, tool = line.get("event"), line.get("tool")
        if event not in (TOOL_CALL, REFUSED) or not tool:
            return
        label = tool if tool in self._tools else OTHER_TOOL
        self.tool_calls.labels(tool=label, outcome=outcome(line)).inc()
        if event != TOOL_CALL:
            return
        duration = line.get("duration_ms")
        if isinstance(duration, int):
            self.tool_call_duration.labels(tool=label).observe(duration / 1000)
        rows = line.get("rows")
        if isinstance(rows, int) and not isinstance(rows, bool):
            self.tool_call_rows.labels(tool=label).observe(rows)

    def jwks_fetched(self, ok: bool) -> None:
        """Count one read of the JWKS and record whether it succeeded."""
        self.jwks_fetches.labels(result="ok" if ok else "failed").inc()
        self.jwks_up.set(1 if ok else 0)

    def render(self) -> tuple[bytes, str]:
        """Return (Prometheus exposition body, content-type)."""
        return generate_latest(self.registry), CONTENT_TYPE_LATEST
