"""Assemble the ASGI application that is actually served.

There is exactly one code path that builds the transport app and mounts the
identity guard on it, whatever the transport. That is deliberate.

The guard once lived only on the ``streamable-http`` branch, while the default
transport was ``sse``: the branch that ran in production had no guard at all,
and every call reached the tools without a verified caller, strict mode or not. A
control that exists in the code, is tested, and is never reached is worse than
no control, because it looks like one. This module makes that shape impossible:
choosing a transport never decides whether the guard is present.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from functools import partial
from typing import Any, Awaitable, Callable, Sequence

from mcp import MCPError
from mcp.types import INVALID_REQUEST

from .audit import RefusalEvent
from .auth import INVALID_TOKEN, Principal
from .config import Config, names_of, proxy_networks
from .extensions import Admission, Extension
from .http_limits import RequestBody, body_limit
from .identity import set_current_bearer, set_current_principal
from .middleware import MISSING_TOKEN, AuthIdentityMiddleware, protected_resource, refusal_reason
from .origins import allowed_origins
from .tools import mark_audited
from .transport_security import transport_security_for

_HTTP_TRANSPORTS = ("sse", "streamable-http")
_TRANSPORTS = _HTTP_TRANSPORTS + ("stdio",)

# The handshake and discovery: the only methods an ``oauth2`` stdio server answers
# without a login, because none of them reaches Trino. Notifications pass too, told
# by their missing request id, never by a name a request could take. Every
# other method, ``tools/call`` and any a later SDK or an extension adds, is admitted
# first: a method missing here is refused a login, never served without one.
_DISCOVERY = frozenset(
    {
        "initialize",
        "ping",
        "server/discover",
        "tools/list",
        "resources/list",
        "resources/templates/list",
        "prompts/list",
    }
)

# Between two pulses of the event loop that serves the tools.
PULSE_SECONDS = 1.0

_CallNext = Callable[[Any], Awaitable[Any]]


def transports_supported() -> tuple[str, ...]:
    """Every transport the server can serve: the two HTTP ones and stdio."""
    return _TRANSPORTS


def run_stdio(
    config: Config,
    mcp: Any,
    *,
    auth_provider: Any,
    extensions: Sequence[Extension] = (),
    client: Any = None,
    audit: Any = None,
) -> None:
    """Serve over stdio for a local host, as one user.

    There is no request, hence no header: the caller is ``MCP_USER_TOKEN``,
    verified by the same provider a bearer header would be, and bound to the
    whole process; once verified, the token is also the bearer the ``jwt``
    identity mode sends to Trino. In strict mode a missing or invalid token
    refuses to start, which is the stdio equivalent of a 401. The extensions'
    guards hold here too, once, for the whole process. In ``oauth2`` mode Trino
    names the user on the first call that is not discovery (see
    `_oauth2_stdio_middleware`), and the guards run on every such call, never at
    start or for discovery. Nothing here writes to stdout: stdout is the protocol
    channel.

    ``audit``, when given, receives one line per refusal (``status`` 0: there is no HTTP
    over stdio), at start or, in ``oauth2`` mode, on a call.
    """
    principal = None
    reason = MISSING_TOKEN
    if auth_provider is not None and config.user_token:
        headers = {"authorization": f"Bearer {config.user_token}"}
        check = getattr(auth_provider, "check", None)
        if check is not None:
            verdict = check(headers)
            principal, reason = verdict.principal, verdict.reason or INVALID_TOKEN
        else:
            principal, reason = auth_provider.verify(headers), INVALID_TOKEN
    if config.auth_required and principal is None:
        _record_stdio_refusal(audit, reason)
        raise PermissionError(
            "MCP_AUTH_REQUIRED=true and MCP_USER_TOKEN is missing or invalid: "
            "refusing to serve over stdio without a verified identity"
        )

    if config.trino_identity_mode == "oauth2":
        if client is None:
            raise ValueError("TRINO_IDENTITY_MODE=oauth2 requires the Trino client before serving")
        set_current_principal(None)
        mcp.middleware.append(
            _oauth2_stdio_middleware(client, partial(_admit, config, extensions, audit=audit))
        )
    else:
        _admit(config, extensions, principal, audit=audit)
    set_current_bearer(config.user_token if principal is not None else None)
    mcp.run(transport="stdio")


def build_asgi_app(
    config: Config,
    mcp: Any,
    *,
    auth_provider: Any,
    extensions: Sequence[Extension] = (),
    on_shutdown: Callable[[], None] | None = None,
    audit: Any = None,
    metrics: Any = None,
    on_stop: Callable[[], None] | None = None,
    pulse: Callable[[], None] | None = None,
) -> Any:
    """Return the transport app for ``config.transport`` with the guard mounted.

    ``audit``, when given, receives one line per request refused before any tool ran, and
    ``metrics`` count them; the client's address in that line is read behind
    ``MCP_TRUSTED_PROXIES``.

    ``on_shutdown``, when given, runs once the transport has shut down, in a worker
    thread, whether or not the transport stopped cleanly: uvicorn shuts the app down
    on SIGTERM and SIGINT before the process ends. ``on_stop``, when given, runs as the
    shutdown starts, before the transport stops, in a worker thread: it cancels the Trino
    queries of the calls still running (`CallGate.cancel_all`), whose threads the
    transport waits for as it stops.

    ``pulse``, when given, runs in the app's event loop every second while the app serves:
    it says that the loop still runs, and writes what is due by the minute.

    Over streamable HTTP, ``MCP_STATELESS_HTTP`` (true by default) serves each request on
    its own, without a session: any replica answers any request, whatever the revision of
    the client. The 2026-07-28 revision has no session in any case. Without a session there is
    no stream outside a call, and a ``GET`` of a client that asks for one is answered 405, as
    the MCP specification says.

    The body of a request to the transport is received whole, behind the guard, within
    `body_limit` and ``MCP_REQUEST_BODY_SECONDS`` (see `RequestBody`).

    ``mcp`` is anything exposing ``sse_app(transport_security=)`` and
    ``streamable_http_app(transport_security=)`` —
    a real MCPServer in production, a stand-in under test. An unknown transport
    raises rather than falling back: a typo in configuration must not silently
    pick a transport. The extensions' routes are added to the app, behind the
    same guard as the protocol.
    """
    # Left unset, the SDK assumes a localhost server and answers 421 to any
    # other Host header: a pod reached by its service name would refuse every
    # call. The setting is always explicit here (see `transport_security`).
    security = transport_security_for(config.allowed_hosts, config.allowed_origins)
    if config.transport == "sse":
        app = mcp.sse_app(transport_security=security)
    elif config.transport == "streamable-http":
        app = mcp.streamable_http_app(
            transport_security=security, stateless_http=config.stateless_http
        )
    else:
        raise ValueError(
            f"no ASGI app for MCP_TRANSPORT {config.transport!r}; "
            f"expected one of {_HTTP_TRANSPORTS} (stdio uses run_stdio)"
        )
    if on_shutdown is not None or on_stop is not None:
        _close_after(app, on_shutdown, on_stop)
    if pulse is not None:
        _beat(app, pulse)
    app.add_middleware(
        RequestBody,
        paths=[route.path for route in app.routes],  # the transport's, not the extensions'
        max_bytes=body_limit(config, other_tools=adds_tools(config, extensions)),
        seconds=config.request_body_seconds,
        no_stream=config.transport == "streamable-http" and config.stateless_http,
    )
    for ext in extensions:
        routes = ext.routes()
        if routes:
            app.routes.extend(routes)
    documents, metadata_url = protected_resource(config.resource_url, config.oidc_issuer)
    app.add_middleware(
        AuthIdentityMiddleware,
        auth_provider=auth_provider,
        require_auth=config.auth_required,
        extensions=tuple(extensions),
        documents=documents,
        metadata_url=metadata_url,
        audit=audit,
        metrics=metrics,
        trusted_proxies=proxy_networks(config.trusted_proxies),
        origins=allowed_origins(config.allowed_origins),
    )
    return app


def adds_tools(config: Config, extensions: Sequence[Extension]) -> bool:
    """Whether a plugin or an extension adds tools to the built-in ones."""
    return bool(names_of(config.tool_plugins)) or any(ext.tool_registrars() for ext in extensions)


def _beat(app: Any, pulse: Callable[[], None]) -> None:
    """Run ``pulse`` every ``PULSE_SECONDS`` in the event loop, as long as the app lives."""
    inner = app.router.lifespan_context

    async def beating() -> None:
        while True:
            pulse()
            await asyncio.sleep(PULSE_SECONDS)

    @contextlib.asynccontextmanager
    async def lifespan(target: Any) -> Any:
        task = asyncio.create_task(beating())
        try:
            async with inner(target) as state:
                yield state
        finally:
            task.cancel()

    app.router.lifespan_context = lifespan


def _close_after(
    app: Any, close: Callable[[], None] | None, stop: Callable[[], None] | None = None
) -> None:
    """Run ``stop`` as the app's own lifespan starts to end, and ``close`` once it has."""
    inner = app.router.lifespan_context

    @contextlib.asynccontextmanager
    async def lifespan(target: Any) -> Any:
        try:
            async with inner(target) as state:
                try:
                    yield state
                finally:
                    if stop is not None:
                        await asyncio.to_thread(stop)
        finally:
            if close is not None:
                await asyncio.to_thread(close)

    app.router.lifespan_context = lifespan


def _record_stdio_refusal(audit: Any, reason: str, user: Principal | None = None) -> None:
    """The audit line of a refusal over stdio: a fresh request id, no address, status 0. A
    refused ``tools/call`` then needs no other line (`mark_audited`)."""
    mark_audited()
    if audit is None:
        return
    audit.record(
        RefusalEvent(
            request_id=uuid.uuid4().hex,
            reason=reason,
            status=0,
            subject=user.subject if user is not None else "",
            client_id=user.client_id if user is not None else "",
        )
    )


def _admit(
    config: Config,
    extensions: Sequence[Extension],
    user: Principal | None,
    audit: Any = None,
) -> None:
    """Apply the stdio admission guards and bind the caller and extension context; a
    refusal is audited, then raised."""
    admission = Admission(headers={}, bearer=config.user_token or None, principal=user, stdio=True)
    for ext in extensions:
        refusal = ext.before_auth(admission) or ext.after_auth(admission)
        if refusal is not None:
            _record_stdio_refusal(audit, refusal_reason(refusal.reason), user)
            detail = f": {refusal.message}" if refusal.message else ""
            raise PermissionError(f"admission refused: {refusal.reason}{detail}")
    set_current_principal(admission.principal)
    for var, value in admission.bindings:
        var.set(value)


def _oauth2_stdio_middleware(
    client: Any, admit: Callable[[Principal], None]
) -> Callable[[Any, _CallNext], Awaitable[Any]]:
    """The SDK middleware of ``oauth2`` over stdio: discovery passes; any other method
    signs in to Trino once (``SELECT current_user``), then admits that user and binds the
    guards' context for this call alone.

    MCP hosts give up on ``initialize`` while a browser login waits, so the login waits
    for the first call that needs Trino. The SDK runs each request in a task of its own,
    from a copy of the context: what the admission binds lives as long as the call. A
    refusal, or Trino naming nobody, answers the request with an ``INVALID_REQUEST``
    error that says why; the call does not run. The user Trino named first stays the
    user of the process, as the user who started it.
    """
    principal: Principal | None = None
    lock = asyncio.Lock()

    async def admit_on_call(ctx: Any, call_next: _CallNext) -> Any:
        nonlocal principal
        # A notification has no request id (the SDK's own test), whatever its name.
        if ctx.request_id is not None and ctx.method not in _DISCOVERY:
            try:
                async with lock:
                    if principal is None:
                        principal = Principal(subject=await asyncio.to_thread(client.current_user))
                admit(principal)
            except PermissionError as exc:
                raise MCPError(INVALID_REQUEST, str(exc)) from None
        return await call_next(ctx)

    return admit_on_call
