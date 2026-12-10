"""Prometheus metrics, injectable with an isolated registry so they are testable.

Counts Trino queries, errors and latency, the reads of the context sources, the requests
refused before any tool ran (by the door, or by the server's limits on tool calls), the tool
calls in flight and the readiness probes; exposed on /metrics by the health app.
A label names a source, a status, a cache result, a refusal reason or a readiness code from
a bounded set, never an object, a user or a value. The readiness probe's own queries are not
counted as queries.
A dedicated `CollectorRegistry` avoids global state shared across instances and tests.
"""

from __future__ import annotations

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)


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
            "busy and rate_limited for a tool call the server's limits refused)",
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

    def jwks_fetched(self, ok: bool) -> None:
        """Count one read of the JWKS and record whether it succeeded."""
        self.jwks_fetches.labels(result="ok" if ok else "failed").inc()
        self.jwks_up.set(1 if ok else 0)

    def render(self) -> tuple[bytes, str]:
        """Return (Prometheus exposition body, content-type)."""
        return generate_latest(self.registry), CONTENT_TYPE_LATEST
