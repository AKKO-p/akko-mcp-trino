"""``MCP_OTEL``: the server's own OpenTelemetry spans (since 0.10.0).

``off``, the default: the MCP SDK's span middleware is removed from the server, so no span
leaves the process even where the environment installs and configures an OpenTelemetry SDK.
``on``: with the ``otel`` extra (the OpenTelemetry SDK and its OTLP/HTTP exporter), the server
sends its own spans to the exporter the standard ``OTEL_*`` variables set, or to the tracer
provider the platform already installed: one SERVER span a request (``tools/call
execute_query``), and one CLIENT span a Trino query of a tool call, which sends Trino its own
``traceparent``. A span never carries a message: its status is ERROR without a description,
no exception event is recorded, ``error.type`` is a code. It never carries the SQL, the
arguments or the result of a tool, the subject, the client id or the client's address:
``akko.mcp_trino.request_id`` joins it to the audit line, which has them.
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from importlib.util import find_spec
from typing import Any, Callable, Iterator, Mapping, Optional

from . import __version__
from .audit import (
    current_mcp_session,
    current_request_id,
    current_trace,
    declared,
    rpc_label,
)

SCOPE = "akko_mcp_trino"
REQUEST_ID = "akko.mcp_trino.request_id"
# The longest tool name a span keeps: the client chose it, and a span's name holds it.
TOOL_NAME_CHARS = 64
IDENTITY_MODE = "akko.mcp_trino.identity_mode"
TRACEPARENT = "traceparent"
MISSING_EXTRA = (
    "MCP_OTEL=on needs the otel extra (pip install 'akko-mcp-trino[otel]'): the OpenTelemetry "
    "SDK and its OTLP/HTTP exporter are not installed"
)
# The SDK's class whose spans carry the message of an unexpected exception: removed always.
SDK_MIDDLEWARE = "OpenTelemetryMiddleware"
# What a span names a query by: the first word of its statement, when it is one.
_OPERATION = re.compile(r"\s*([A-Za-z]+)")
_NETWORK_TRANSPORT = {"stdio": "pipe"}

_tracer: Any = None
_provider: Any = None


def sdk_installed() -> bool:
    """Whether the ``otel`` extra is installed: the OpenTelemetry SDK and its OTLP/HTTP
    exporter."""
    try:
        return all(
            find_spec(name) is not None
            for name in ("opentelemetry.sdk.trace", "opentelemetry.exporter.otlp.proto.http")
        )
    except ModuleNotFoundError:
        return False


def problems(config: Any) -> list[str]:
    """What stops a server configured by ``config`` from starting, for OpenTelemetry."""
    if config.otel == "on" and not sdk_installed():
        return [MISSING_EXTRA]
    return []


def check_line(config: Any) -> str:
    """What ``--check`` says of OpenTelemetry."""
    if config.otel != "on":
        return "opentelemetry: off, no span leaves the server, even with an SDK in the environment"
    return (
        "opentelemetry: on, the server's own spans (a request, a Trino query) to the OTLP/HTTP "
        "exporter the OTEL_* variables set, without a statement, a message or a person"
    )


def drop_sdk_spans(mcp: Any) -> int:
    """Remove the MCP SDK's span middleware from ``mcp``; how many were removed."""
    middleware = getattr(mcp, "middleware", None)
    if not isinstance(middleware, list):
        return 0
    kept = [one for one in middleware if type(one).__name__ != SDK_MIDDLEWARE]
    removed = len(middleware) - len(kept)
    middleware[:] = kept
    return removed


def start(config: Any, provider: Any = None) -> Any:
    """With ``MCP_OTEL=on``, the tracer of the server's spans, from ``provider``, else from the
    SDK tracer provider the platform installed, else from one built on the ``OTEL_*``
    variables with a batched OTLP/HTTP exporter; returns the provider. With ``off``, none."""
    global _tracer, _provider
    if config.otel != "on":
        _tracer = _provider = None
        return None
    if provider is None:
        provider = _platform_provider() or _own_provider()
    _provider = provider
    _tracer = provider.get_tracer(SCOPE, __version__)
    return provider


def _platform_provider() -> Any:
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider

    current = trace.get_tracer_provider()
    return current if isinstance(current, TracerProvider) else None


def _own_provider() -> Any:  # pragma: no cover - the exporter's network, proven by running it
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    # The resource takes OTEL_SERVICE_NAME and OTEL_RESOURCE_ATTRIBUTES over these defaults;
    # the sampler is OTEL_TRACES_SAMPLER's, the exporter's address OTEL_EXPORTER_OTLP_*.
    resource = Resource.create({"service.name": "akko-mcp-trino", "service.version": __version__})
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    return provider


def stop() -> None:
    """Send the spans not sent yet, then forget the tracer."""
    global _tracer, _provider
    provider, _tracer, _provider = _provider, None, None
    if provider is not None and hasattr(provider, "force_flush"):
        provider.force_flush()


def enabled() -> bool:
    """Whether the server sends its own spans."""
    return _tracer is not None


def _no_message(span: Any, code: str) -> None:
    from opentelemetry.trace import Status, StatusCode

    span.set_attribute("error.type", code)
    span.set_status(Status(StatusCode.ERROR))


def _parent() -> Any:
    """The context of the trace the request belongs to (the client's ``_meta``, or the header of
    a trusted proxy), as the audit read it; None without one."""
    from opentelemetry.trace import (
        NonRecordingSpan,
        SpanContext,
        TraceFlags,
        set_span_in_context,
    )

    trace_id, span_id, _ = current_trace()
    if not trace_id:
        return None
    context = SpanContext(
        int(trace_id, 16),
        int(span_id, 16),
        is_remote=True,
        trace_flags=TraceFlags(TraceFlags.SAMPLED),
    )
    return set_span_in_context(NonRecordingSpan(context))


def server_spans(identity_mode: str, transport: str) -> Callable[[Any, Callable[[Any], Any]], Any]:
    """The SDK middleware that wraps each request in the server's SERVER span, named and
    described as the OpenTelemetry conventions for MCP say, without a message."""

    async def span(ctx: Any, call_next: Callable[[Any], Any]) -> Any:
        if _tracer is None:
            return await call_next(ctx)
        from opentelemetry.trace import SpanKind

        method = getattr(ctx, "method", "") or ""
        params = getattr(ctx, "params", None)
        name = params.get("name") if isinstance(params, Mapping) else None
        # The client chose the name: a span keeps it printable and bounded, as the audit does.
        target = declared(name, TOOL_NAME_CHARS) or None
        attributes: dict[str, Any] = {
            "mcp.method.name": method,
            "network.transport": _NETWORK_TRANSPORT.get(transport, "tcp"),
            IDENTITY_MODE: identity_mode,
        }
        protocol = getattr(ctx, "protocol_version", None)
        if protocol:
            attributes["mcp.protocol.version"] = str(protocol)
        request_id = rpc_label(getattr(ctx, "request_id", None))
        if request_id:
            attributes["jsonrpc.request.id"] = request_id
        if method == "tools/call":
            attributes["gen_ai.operation.name"] = "execute_tool"
            if target is not None:
                attributes["gen_ai.tool.name"] = target
        session = current_mcp_session()
        if session:
            attributes["mcp.session.id"] = session
        ours = current_request_id()
        if ours:
            attributes[REQUEST_ID] = ours
        with _tracer.start_as_current_span(
            f"{method} {target}" if target else method,
            context=_parent(),
            kind=SpanKind.SERVER,
            attributes=attributes,
            record_exception=False,
            set_status_on_exception=False,
        ) as current:
            try:
                result = await call_next(ctx)
            except Exception as exc:
                code = _error_code(exc)
                current.set_attribute("rpc.response.status_code", code)
                _no_message(current, code)
                raise
            if method == "tools/call" and _is_error(result):
                if not current.attributes.get("error.type"):
                    _no_message(current, "tool_error")
            return result

    return span


def _error_code(exc: BaseException) -> str:
    """The code of a failure: a JSON-RPC error's number, else the exception's type name."""
    error = getattr(exc, "error", None)
    code = getattr(error, "code", None)
    if isinstance(code, int):
        return str(code)
    if type(exc).__name__ == "ValidationError":
        return "-32602"  # invalid params, as the SDK answers it
    return type(exc).__qualname__


def _is_error(result: Any) -> bool:
    if isinstance(result, Mapping):
        return result.get("isError") is True
    return getattr(result, "is_error", False) is True


def call_ended(request_id: str, error: str) -> None:
    """What the audit line of a tool call says, on the request's span: the request id (over
    stdio it is drawn in the call), and the error's code, never a message."""
    if _tracer is None:
        return
    from opentelemetry import trace

    span = trace.get_current_span()
    if not span.is_recording():
        return
    if request_id:
        span.set_attribute(REQUEST_ID, request_id)
    if error:
        _no_message(span, error)


class TrinoSpan:
    """The CLIENT span of one Trino query of a tool call: ``headers`` holds the
    ``traceparent`` sent to Trino; ``ended`` says how it ended."""

    def __init__(self, span: Any) -> None:
        """Wrap ``span``, a recording one or not, and compute the headers it sends."""
        self._span = span
        context = span.get_span_context()
        self.headers = {
            TRACEPARENT: f"00-{context.trace_id:032x}-{context.span_id:016x}-"
            f"{int(context.trace_flags):02x}"
        }

    def ended(self, query_id: Any, rows: Optional[int], error: Optional[BaseException]) -> None:
        """Record Trino's query id, the rows returned, and the error's name, never its message."""
        if isinstance(query_id, str):
            self._span.set_attribute("trino.query_id", query_id)
        if rows is not None:
            self._span.set_attribute("db.response.returned_rows", rows)
        if error is not None:
            name = getattr(error, "error_name", None)
            _no_message(
                self._span, name if isinstance(name, str) and name else type(error).__name__
            )


@contextmanager
def trino_span(
    config: Any, sql: str, table: Optional[str] = None, *, traced: bool = True
) -> Iterator[Optional[TrinoSpan]]:
    """The CLIENT span of a Trino query run now, named after the operation and, when it names
    one table only, ``table``; None when the server sends no span, or the query is not
    ``traced`` (outside a tool call, a readiness probe)."""
    if _tracer is None or not traced:
        yield None
        return
    from opentelemetry.trace import SpanKind

    match = _OPERATION.match(sql)
    operation = match[1].upper() if match else ""
    attributes: dict[str, Any] = {
        "db.system.name": "trino",
        "server.address": config.trino_host,
        "server.port": config.trino_port,
    }
    if config.trino_catalog:
        attributes["db.namespace"] = config.trino_catalog
    if operation:
        attributes["db.operation.name"] = operation
    if table and operation:
        attributes["db.collection.name"] = table
    name = f"{operation} {table}" if table and operation else operation or "trino"
    with _tracer.start_as_current_span(
        name,
        kind=SpanKind.CLIENT,
        attributes=attributes,
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        yield TrinoSpan(span)
