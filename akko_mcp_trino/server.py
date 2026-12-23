"""Server assembly.

`build_server` creates the MCPServer instance and the Trino client, registers the
generic tools, then applies any extra tool registrars a product wants to add.
Registrars add tools; extensions (below) add the rest, never in place of the core.

A registrar is ``(mcp, client)`` or ``(mcp, client, tools)``. Either way, every
tool it adds through ``mcp.tool()`` or ``mcp.add_tool()`` is audited like a
built-in one; the three-argument form also receives the `ToolContext` (audit,
a governed ``run``, describers of ``describe_table``). A tool registered with
``tools.tool()`` answers once, like the built-in tools; a tool added with ``mcp.tool()``
or ``mcp.add_tool()`` keeps the SDK's default and may pass ``structured_output=False``.

Extensions (see `akko_mcp_trino.extensions`) are applied here too: their
identity modes, the audit they wrap, the client tags of the queries, and their
tool registrars, which run before the plugins'.
"""

from __future__ import annotations

import inspect
from typing import Any, Callable, Iterable, Mapping, Sequence, Tuple

from . import __version__, spans
from .audit import (
    TRACE_FROM_CLIENT,
    TRACE_FROM_EDGE,
    edge_trace,
    mcp_client_label,
    parse_traceparent,
    reset_current_mcp_client,
    reset_current_rpc,
    reset_current_trace,
    set_current_mcp_client,
    set_current_rpc,
    set_current_trace,
)
from .config import BUILTIN_TOOLS, Config, names_of
from .context import ContextChain, ContextLoop, ContextProvider, ContextSettings, ContextSetup
from .execution import CallGate
from .extensions import Extension
from .parse_pool import ParsePool
from .progress import progress_reports, takes_context
from .sql_guard import parse_extra_reads
from .tools import audited, register_query_tools, unrun_calls
from .trino_client import TrinoClient, resolve_identity

# A tool registrar receives (mcp, client) or (mcp, client, tools) and adds its tools.
ToolRegistrar = Callable[..., None]


def _default_mcp_factory(
    name: str,
    instructions: str | None = None,
):  # pragma: no cover - production factory (real MCPServer), proven by running it
    # Lazy import: the SDK server is only needed for real assembly, which keeps
    # build_server testable through an injected mcp_factory.
    from mcp.server.mcpserver import MCPServer

    return MCPServer(name, instructions=instructions, version=__version__)


def instructions_for(config: Config) -> str:
    """What the server tells every MCP host at initialization: the warnings of its
    configuration (see ``Config.warnings``), and the built-in tools it exposes when the
    administrator chose fewer than the nine; nothing otherwise."""
    parts = []
    warnings = config.warnings()
    if warnings:
        parts.append(
            "WARNING, set by the administrator of this server: " + "; ".join(warnings) + "."
        )
    if config.tools_restricted():
        parts.append(
            "The administrator of this server exposes these tools only: "
            + ", ".join(config.exposed_tools())
            + "."
        )
    return " ".join(parts)


class _AuditedServer:
    """The MCP server as a tool plugin sees it: every tool it adds is audited, runs through
    the same gate, and is due within the same time budget as a built-in one. The SDK's
    default for structured output is kept; a plugin may pass ``structured_output=False`` to
    send its answers once, as text."""

    def __init__(
        self,
        mcp: Any,
        audit: Any,
        budget_seconds: float,
        max_names: int,
        identity_mode: str = "",
        gate: Any = None,
    ) -> None:
        self._mcp, self._audit, self._budget = mcp, audit, budget_seconds
        self._max_names, self._identity_mode = max_names, identity_mode
        self._gate = gate
        self.names: list[str] = []  # the tools a plugin or an extension added
        self.own_progress: set[str] = set()  # those that may report their own progress

    def tool(self, *args: Any, **kwargs: Any) -> Callable[[Callable], Callable]:
        """The server's ``tool`` decorator, with the audit wrapped around the function."""
        register = self._mcp.tool(*args, **kwargs)
        name = kwargs.get("name") or (args[0] if args else None)

        def deco(fn: Callable) -> Callable:
            self._added(name or fn.__name__, fn)
            return register(
                audited(
                    self._audit,
                    fn,
                    name=name,
                    budget_seconds=self._budget,
                    max_names=self._max_names,
                    identity_mode=self._identity_mode,
                    gate=self._gate,
                )
            )

        return deco

    def add_tool(self, fn: Callable, *args: Any, **kwargs: Any) -> Any:
        """The server's ``add_tool``, with the audit wrapped around the function."""
        name = kwargs.get("name") or (args[0] if args else None)
        self._added(name or fn.__name__, fn)
        wrapped = audited(
            self._audit,
            fn,
            name=name,
            budget_seconds=self._budget,
            max_names=self._max_names,
            identity_mode=self._identity_mode,
            gate=self._gate,
        )
        return self._mcp.add_tool(wrapped, *args, **kwargs)

    def _added(self, name: str, fn: Callable) -> None:
        self.names.append(name)
        if takes_context(fn):
            self.own_progress.add(name)

    def __getattr__(self, attr: str) -> Any:
        return getattr(self._mcp, attr)


def request_binding(metrics: Any = None) -> Callable[[Any, Callable[[Any], Any]], Any]:
    """The SDK middleware that binds, while a message is handled, what the audit line says of
    the request (see ``bind_mcp_client``); ``metrics``, when given, count the trace contexts
    ignored as invalid."""

    async def bind(ctx: Any, call_next: Callable[[Any], Any]) -> Any:
        params = getattr(getattr(ctx, "session", None), "client_params", None)
        info = getattr(params, "client_info", None)
        token = set_current_mcp_client(
            mcp_client_label(getattr(info, "name", None), getattr(info, "version", None))
        )
        rpc = set_current_rpc(
            getattr(ctx, "protocol_version", None), getattr(ctx, "request_id", None)
        )
        trace = set_current_trace(*_trace_of(getattr(ctx, "meta", None), metrics))
        try:
            return await call_next(ctx)
        finally:
            reset_current_trace(trace)
            reset_current_rpc(rpc)
            reset_current_mcp_client(token)

    return bind


def _trace_of(meta: Any, metrics: Any) -> tuple[str, str, str]:
    """The trace context of a message: the ``traceparent`` of its ``_meta`` (``client``),
    else the header a trusted proxy set (``edge``), else none. An invalid ``traceparent`` in
    ``_meta`` is ignored and counted. ``tracestate`` and ``baggage`` are never read."""
    value = meta.get("traceparent") if isinstance(meta, Mapping) else None
    if value is not None:
        ids = parse_traceparent(value)
        if ids is not None:
            return (*ids, TRACE_FROM_CLIENT)
        if metrics is not None:
            metrics.trace_context_invalid.inc()
    edge = edge_trace()
    if edge[0]:
        return (*edge, TRACE_FROM_EDGE)
    return ("", "", "")


# The binding without metrics: the MCP client as it declared itself (``clientInfo``: at
# initialization, or in the request's ``_meta`` from the 2026-07-28 revision), its name and
# version, bounded, for the audit line; the protocol revision of the message and its JSON-RPC
# id; and the trace context the request carried. Declared, never verified: any client may
# write any name, any id and any trace.
bind_mcp_client = request_binding()


def _takes_tools(registrar: Any) -> bool:
    """True when the registrar accepts a third positional argument, the ToolContext."""
    try:
        inspect.signature(registrar).bind(None, None, None)
    except (TypeError, ValueError):
        return False
    return True


def _expose(config: Config, mcp: Any, added: list[str]) -> list[str]:
    """Remove the tools the configuration leaves out (``Config.exposed_tools``, and the
    added tools ``MCP_EXCLUDE_TOOLS`` names): a tool left out is absent from tools/list,
    and a call to it is refused as one to an unknown tool. An excluded name that is no
    tool of this server, or nothing left to expose, refuses to start. Returns the tools
    exposed: the built-in ones, then the added ones, in the order they were registered."""
    exposed = set(config.exposed_tools())
    for name in BUILTIN_TOOLS:
        if name not in exposed:
            mcp.remove_tool(name)
    excluded = set(names_of(config.exclude_tools))
    for name in sorted(excluded - set(BUILTIN_TOOLS)):
        if name not in added:
            raise ValueError(
                f"MCP_EXCLUDE_TOOLS names {name!r}, which is no tool of this server; the tools "
                f"are {', '.join([*BUILTIN_TOOLS, *added])}"
            )
        mcp.remove_tool(name)
    if not exposed and not set(added) - excluded:
        raise ValueError("MCP_TOOLSETS, MCP_TOOLS and MCP_EXCLUDE_TOOLS leave no tool exposed")
    return [*config.exposed_tools(), *[name for name in added if name not in excluded]]


def build_server(
    config: Config,
    *,
    extra_tool_registrars: Iterable[ToolRegistrar] = (),
    mcp_factory: Callable[..., Any] = _default_mcp_factory,
    metrics: Any = None,
    audit: Any = None,
    extensions: Sequence[Extension] = (),
    context_providers: Sequence[ContextProvider] = (),
    context_started: Callable[[ContextSetup], None] | None = None,
    gate: CallGate | None = None,
    tools_exposed: Callable[[list[str]], None] | None = None,
) -> Tuple[Any, TrinoClient]:
    """Assemble the server. `mcp_factory` is injectable so assembly can be tested
    without depending on an SDK version. `metrics`, when given, instruments the client;
    `audit`, when given, receives one record per tool call, a plugin's included, through
    whatever the extensions wrap around it; `extensions` add identity modes, client tags
    and tools (see `akko_mcp_trino.extensions`). An identity mode that cannot serve its
    settings refuses to start, and so does a setting no server can serve
    (``Config.problems``). The warnings of the configuration (``Config.warnings``) go to
    every host in the instructions of the initialization: ``mcp_factory`` then
    receives them as ``instructions``. `context_providers`, when given, start the context
    loop (one thread) and build the chain the tools read them through; `context_started`
    receives that setup, for whoever must reset the chain or close it
    (``ContextSetup.close``). Without providers nothing is started. Every tool call, a
    plugin's included, runs through ``gate``, by default the one the configuration sets
    (``CallGate.from_config``: ``MCP_MAX_CONCURRENT_CALLS``, ``MCP_RATE_LIMIT_*``); whoever
    must cancel the calls in flight passes their own. ``tools_exposed``, when given, receives
    the names of the tools the server exposes, a plugin's included, once they are known."""
    problems = [*config.problems(), *spans.problems(config)]
    if problems:
        raise ValueError("; ".join(problems))
    instructions = instructions_for(config)
    mcp = (
        mcp_factory(config.server_name, instructions=instructions)
        if instructions
        else mcp_factory(config.server_name)
    )
    exts = tuple(extensions)

    def tags() -> list[str]:
        return [tag for ext in exts for tag in ext.client_tags()]

    if gate is None:
        gate = CallGate.from_config(config, metrics)
    client = TrinoClient(
        config,
        metrics=metrics,
        identity=resolve_identity(config, exts),
        tags=tags if exts else None,
    )
    if audit is not None:
        for ext in exts:
            audit = ext.wrap_audit(audit)
    # The MCP SDK's spans carry the message of an unexpected exception: never sent. With
    # MCP_OTEL=on, the server's own span wraps each request, inside the binding it reads.
    spans.drop_sdk_spans(mcp)
    middleware = getattr(mcp, "middleware", None)
    # The tools the server exposes, known once they are all registered: a tools/call for any
    # other name is refused unknown_tool.
    known: set[str] = set()
    # The tools that may report their own progress, known at the same moment.
    own_progress: set[str] = set()
    if isinstance(middleware, list):
        middleware.append(request_binding(metrics))
        if config.otel == "on":
            middleware.append(spans.server_spans(config.trino_identity_mode, config.transport))
        if config.progress_seconds > 0:
            middleware.append(progress_reports(config.progress_seconds, own_progress))
        # Inside the binding: the line of a call no tool ran for says what the request said.
        middleware.append(unrun_calls(audit, metrics, known, config.trino_identity_mode))
    # The loop is only built here: its thread starts once every tool is registered.
    loop = ContextLoop()
    context = None
    if context_providers:
        chain = ContextChain(
            context_providers, ContextSettings.from_config(config), loop=loop, metrics=metrics
        )
        context = ContextSetup(chain, config, loop)
    tools = register_query_tools(
        mcp,
        client,
        read_only=config.read_only,
        audit=audit,
        call_timeout_seconds=config.call_timeout_seconds,
        session_catalog=config.trino_catalog,
        describe_notes=[ext.describe_table_doc() for ext in exts],
        max_rows=config.max_rows,
        max_catalogs=config.max_catalogs,
        describe_schema_tables=config.describe_schema_tables,
        describe_schema_columns=config.describe_schema_columns,
        search_min_length=config.search_min_length,
        search_max_words=config.search_max_words,
        search_max_word_length=config.search_max_word_length,
        search_reserve_seconds=config.search_reserve_seconds,
        search_concurrency=config.search_concurrency,
        search_max_threads=config.search_max_threads,
        audit_max_names=config.audit_max_names,
        identity_mode=config.trino_identity_mode,
        describe_max_columns=config.describe_max_columns,
        extra_reads=parse_extra_reads(config.extra_read_commands),
        context=context,
        profile_max_columns=config.profile_max_columns,
        profile_sample_rows=config.profile_sample_rows,
        profile_modes=config.allowed_profile_modes(),
        profile_value_chars=config.profile_value_chars,
        profile_type_chars=config.profile_type_chars,
        profile_describe_rows=config.profile_describe_rows,
        profile_client_tag=config.profile_client_tag,
        profile_timeout_seconds=config.profile_timeout_seconds,
        profile_max_concurrent=config.profile_max_concurrent,
        max_sql_chars=config.max_sql_chars,
        max_sql_nesting=config.max_sql_nesting,
        max_result_bytes=config.max_result_bytes,
        max_cell_chars=config.max_cell_chars,
        comment_chars=config.comment_chars,
        clean_cells=config.clean_cells,
        parser=ParsePool(config.sql_parse_workers, config.sql_parse_seconds, metrics=metrics),
        gate=gate,
    )
    plugin_view = _AuditedServer(
        mcp,
        audit,
        config.call_timeout_seconds,
        config.audit_max_names,
        config.trino_identity_mode,
        gate,
    )
    registrars = [r for ext in exts for r in ext.tool_registrars()]
    for registrar in [*registrars, *extra_tool_registrars]:
        if _takes_tools(registrar):
            registrar(plugin_view, client, tools)
        else:
            registrar(plugin_view, client)
    exposed = _expose(config, mcp, plugin_view.names)
    known.update(exposed)
    own_progress.update(plugin_view.own_progress, tools.own_progress)
    if tools_exposed is not None:
        tools_exposed(exposed)
    if context is not None:
        loop.start()
        if context_started is not None:
            context_started(context)
    return mcp, client
