"""Trino client: one connection per query, bounded execution, the identity of a mode.

Who the server is for Trino is an identity mode, chosen by ``TRINO_IDENTITY_MODE``.
The core has four:

* ``jwt``, the default: every query runs as the verified caller. The server
  exchanges the caller's token, issued for this server, for a token whose
  audience is Trino (OAuth 2.0 Token Exchange, RFC 8693, see
  `akko_mcp_trino.token_exchange`). Trino verifies that token with its JWT
  authenticator and its access control (Ranger, OPA, file rules) decides for the
  caller. The caller's own token goes to the identity provider for the exchange,
  never to Trino: the MCP authorization specification forbids passing it through.
* ``impersonation``, for an identity provider that cannot exchange tokens: the
  server authenticates to Trino as its own account (``TRINO_USER`` with
  ``TRINO_PASSWORD``, or a client certificate), and asks Trino to run the query
  as the verified caller. Trino allows it under an impersonation rule that only
  this account has. The caller's name comes from their verified token, never from
  a header they wrote.
* ``service``, only when named: every query runs as ``TRINO_USER``, the same for
  every caller. The server says so at start and in its instructions to hosts.
* ``oauth2``, stdio only: Trino authenticates the local user through its browser
  login and names the user, never ``TRINO_USER``. One authentication object reuses
  the driver's token cache and handles reauthentication. The first call that is not
  discovery verifies the identity with ``SELECT current_user``
  (`TrinoClient.current_user`), the one query that runs before a caller is bound;
  every other query needs that verified caller, as in ``jwt`` and ``impersonation``.

The ``jwt`` and ``impersonation`` modes refuse to start unless the door requires
a verified token, and refuse a query without a verified caller: never run as
anyone else. A password, a token or a certificate never travels over plain http.
An extension may add other modes (see `akko_mcp_trino.extensions`); an unknown
mode refuses to start.

Every query tells Trino where it comes from: the source is the server name
(``TRINO_SOURCE`` overrides it). Results are bounded twice: one row more than
the cap is read to say whether the answer was cut (``truncated``), and a query
that outlives ``TRINO_QUERY_TIMEOUT_SECONDS`` is cancelled in Trino. Within a
tool call that has a time budget (``MCP_CALL_TIMEOUT_SECONDS``), a query also
gets no more than what is left of it: past the call's deadline none starts,
and the one running is cancelled. A query given a `Cancellation` is cancelled in
Trino too, at once, when its caller no longer needs it, and so is every query of a tool
call the gate cancels (`akko_mcp_trino.execution.cancel_call`: the client left, or the call
ran out of its budget). A query with a budget waits for one answer of Trino no longer
than that budget, and makes only the attempts that fit in it, so that a Trino that accepts
and never answers costs the budget, not three times ``TRINO_REQUEST_TIMEOUT_SECONDS``.

The statements of the filter by Trino's rights carry the client tag ``mcp-gate``
(`GATE_TAG`, by `gate_runner`), on top of an extension's tags, so that Trino's
history and its access decisions tell them from the agent's own queries. Every query of a
call also tells Trino which call it runs for (`akko_mcp_trino.trino_call`): the trace token,
the client info, the tags ``request_id=`` and ``tool=``, and, when asked, a comment.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import re
import threading
import time
import warnings
import webbrowser
from typing import TYPE_CHECKING, Any, Callable, Iterator, Optional, Protocol, Sequence, Union

import httpx
import trino
import trino.auth
import trino.constants
from urllib3.exceptions import InsecureRequestWarning

from . import spans
from .audit import ToolCall, current_call, note, sql_digest, time_allowed
from .config import Config
from .identity import current_bearer
from .token_exchange import TokenExchange
from .trino_call import call_headers, call_tags, commented

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .extensions import Extension

# Until Trino answers the POST of a statement, the query has no name and a cancel stops
# nothing; past its budget, the cancel is tried again this often until the query has one.
_RECANCEL_SECONDS = 0.05


# The most attempts of the Trino client at each request; a query with a budget makes only those
# that fit in it.
_ATTEMPTS = trino.constants.DEFAULT_MAX_ATTEMPTS

# The time budget of the readiness probe while it queries Trino, None otherwise: its queries
# are not the agents' and stay out of the query metrics (the health app counts the probes on
# their own), and none of them waits longer than the probe may.
_probing: contextvars.ContextVar[Optional[float]] = contextvars.ContextVar(
    "mcp_trino_probing", default=None
)

# How long Trino's public /v1/info is waited for outside a probe.
INFO_TIMEOUT_SECONDS = 5.0


def probe_timeout() -> Optional[float]:
    """The time budget of the readiness probe running in this context, or None."""
    return _probing.get()


class TrinoNotReady(RuntimeError):
    """Trino answered, but is not ready to serve: ``code`` says why, in a word the
    readiness probe may publish (``trino_starting``, ``trino_unavailable``)."""

    def __init__(self, code: str, message: str) -> None:
        """Keep the ``code`` and the ``message``, which may name the address of Trino."""
        super().__init__(message)
        self.code = code


class QueryCancelled(Exception):
    """A query stopped by its `Cancellation`: its caller no longer needs the answer."""


class Cancellation:
    """A signal that stops the queries given it, each cancelled in Trino at once.

    A query registers how to stop itself while it runs (``watch``); ``cancel`` stops every
    one registered, each in a short thread of its own, side by side, and returns at once;
    any query asked afterwards never starts. A query that ended before is not touched.
    ``wait`` returns once every stop has ended, which it does when its query ends."""

    def __init__(self) -> None:
        """A signal not yet given, with no query registered."""
        self._lock = threading.Lock()
        self._stops: list[Callable[[], None]] = []
        self._threads: list[threading.Thread] = []
        self._cancelled = False

    def is_set(self) -> bool:
        """Whether ``cancel`` was called."""
        return self._cancelled

    def watch(self, stop: Callable[[], None]) -> Callable[[], None]:
        """Call ``stop`` on ``cancel``, or now if it was called; returns what unregisters it."""
        with self._lock:
            if not self._cancelled:
                self._stops.append(stop)
                return lambda: self._forget(stop)
        stop()
        return lambda: None

    def _forget(self, stop: Callable[[], None]) -> None:
        with self._lock:
            if stop in self._stops:
                self._stops.remove(stop)

    def cancel(self) -> None:
        """Stop every query registered, and every one asked from now on, without waiting:
        a query Trino has not named yet is tried again until it is, and that wait is paid
        once for all of them, not one after another."""
        with self._lock:
            self._cancelled = True
            stops, self._stops = self._stops, []
        for stop in stops:
            thread = threading.Thread(target=stop, name="mcp-cancel", daemon=True)
            try:
                thread.start()
            except Exception:  # noqa: BLE001 - no thread to spare: stopped here, at once
                stop()
                continue
            self._threads.append(thread)

    def wait(self, timeout: Optional[float] = None) -> None:
        """Return once every stop ``cancel`` started has ended, or ``timeout`` seconds in
        all have passed when it is given."""
        end = None if timeout is None else time.monotonic() + timeout
        for thread in self._threads:
            thread.join(None if end is None else max(0.0, end - time.monotonic()))


# The client tag of the statements the filter by Trino's rights runs for a caller.
GATE_TAG = "mcp-gate"

_query_tags: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar(
    "mcp_query_tags", default=()
)


@contextlib.contextmanager
def query_tags(*tags: str) -> Iterator[None]:
    """Add ``tags`` to the client tags of every query run in the block."""
    token = _query_tags.set(_query_tags.get() + tags)
    try:
        yield
    finally:
        _query_tags.reset(token)


def gate_runner(run: Callable[..., dict]) -> Callable[..., dict]:
    """``run``, each statement of which carries the client tag `GATE_TAG`."""

    def gated(*args: Any, **kwargs: Any) -> dict:
        with query_tags(GATE_TAG):
            return run(*args, **kwargs)

    return gated


def quiet_unverified_trino(config: Config) -> None:
    """With ``TRINO_VERIFY=false`` over https, the server says once, at start and in
    ``--check``, that Trino's certificate is not verified; urllib3 would repeat it on every
    request to Trino, readiness probes included. Its ``InsecureRequestWarning`` is ignored for
    requests to Trino's host only, never for another host, and only when verification is off.
    Adding the same filter again replaces it: one client or many, the list keeps one. urllib3
    names an IPv6 host without its brackets ([::1] is '::1'), and the match ignores case, as
    urllib3 lowers the host's."""
    if config.trino_http_scheme != "https" or verify_setting(config) is not False:
        return
    host = config.trino_host
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    warnings.filterwarnings(
        "ignore",
        message=re.escape(f"Unverified HTTPS request is being made to host '{host}'"),
        category=InsecureRequestWarning,
    )


def verify_setting(config: Config) -> Union[bool, str]:
    """``TRINO_VERIFY`` as the Trino client takes it: True, False, or a CA bundle path."""
    v = config.trino_verify.strip()
    if v.lower() == "true":
        return True
    if v.lower() == "false":
        return False
    return v  # a CA bundle path


class IdentityMode(Protocol):
    """Who the server is for Trino, query by query."""

    def describe(self) -> list[str]:  # pragma: no cover - protocol
        """Lines ``--check`` prints, never a secret; raises ValueError when the mode
        cannot serve its settings, so the server refuses to start."""
        ...

    def connection(self, user: Optional[str]) -> tuple[Optional[str], Any]:
        """The Trino user and the authentication of one query run for ``user`` (the
        verified caller's subject, or None); a Trino user of None sends no user, and
        Trino runs the query as the principal it authenticated. Raises PermissionError
        when the mode cannot run it."""
        ...  # pragma: no cover - protocol

    def ping(self, client: "TrinoClient") -> None:  # pragma: no cover - protocol
        """Readiness: raise when Trino cannot serve this mode now."""
        ...


def _server_account(cfg: Config) -> tuple[str, Any]:
    """The line ``--check`` prints and the authentication of the server's own Trino
    account: a client certificate (mTLS), a password, or nothing for a local Trino.
    Refuses a secret over plain http, and a certificate without its key."""
    if bool(cfg.trino_client_cert) != bool(cfg.trino_client_key):
        raise ValueError("TRINO_CLIENT_CERT and TRINO_CLIENT_KEY go together")
    if (cfg.trino_password or cfg.trino_client_cert) and cfg.trino_http_scheme != "https":
        raise ValueError(
            "TRINO_PASSWORD or TRINO_CLIENT_CERT is set but TRINO_HTTP_SCHEME is not https"
        )
    if cfg.trino_client_cert:
        return "client certificate", trino.auth.CertificateAuthentication(
            cfg.trino_client_cert, cfg.trino_client_key
        )
    if cfg.trino_password:
        return "password set", trino.auth.BasicAuthentication(cfg.trino_user, cfg.trino_password)
    return "no password", None


def _require_verified_callers(cfg: Config) -> None:
    """A mode that runs every query as the caller needs a door that refuses a request
    without a verified token (401), rather than a query that fails later."""
    if not (cfg.auth_enabled and cfg.auth_required):
        raise ValueError(
            f"TRINO_IDENTITY_MODE={cfg.trino_identity_mode} runs every query as the verified "
            f"caller and needs MCP_AUTH_ENABLED=true and MCP_AUTH_REQUIRED=true; to run every "
            f"query as TRINO_USER instead, set TRINO_IDENTITY_MODE=service"
        )


def _verified_caller(cfg: Config, user: Optional[str]) -> str:
    if not user:
        raise PermissionError(
            f"TRINO_IDENTITY_MODE={cfg.trino_identity_mode} and the request has no verified "
            f"caller: refusing to run the query as anyone else"
        )
    return user


class ServiceIdentity:
    """``service``: every query runs as ``TRINO_USER``, the identity the administrator
    configured; a client certificate or ``TRINO_PASSWORD`` when one is set."""

    def __init__(self, config: Config) -> None:
        """Keep the core's settings."""
        self._config = config

    def describe(self) -> list[str]:
        """The configured user and how it authenticates, never the secret; refuses a
        secret over plain http."""
        cfg = self._config
        secret, _ = _server_account(cfg)
        return [f"trino identity: {cfg.trino_user} ({secret}), the same for every caller"]

    def connection(self, user: Optional[str]) -> tuple[str, Any]:
        """The configured user, whoever the caller."""
        cfg = self._config
        return cfg.trino_user, _server_account(cfg)[1]

    def ping(self, client: "TrinoClient") -> None:
        """A bounded ``SELECT 1`` as the configured identity."""
        client.query("SELECT 1")


class OAuth2Identity:
    """``oauth2``: one local user's native Trino browser login, cached by the driver."""

    def __init__(self, config: Config) -> None:
        """Keep the core's settings and one authentication object for all connections,
        created only on first use."""
        self._config = config
        self._auth: Any = None

    def describe(self) -> list[str]:
        """Refuse shared HTTP transports and unencrypted authentication."""
        if self._config.transport != "stdio":
            raise ValueError("TRINO_IDENTITY_MODE=oauth2 requires MCP_TRANSPORT=stdio")
        if self._config.trino_http_scheme != "https":
            raise ValueError("TRINO_IDENTITY_MODE=oauth2 requires TRINO_HTTP_SCHEME=https")
        return [
            "trino identity: native OAuth2 browser login, verified by SELECT current_user "
            "(TRINO_USER is ignored)"
        ]

    def connection(self, user: Optional[str]) -> tuple[Optional[str], Any]:
        """The connection of a query run for ``user``, the subject Trino named at sign-in;
        refuses a query without it, so nothing reaches Trino outside an admission."""
        _verified_caller(self._config, user)
        return self.sign_in()

    def sign_in(self) -> tuple[None, Any]:
        """The connection of the identity check alone (`TrinoClient.current_user`): no
        Trino user, so Trino names the user it authenticated, never ``TRINO_USER``; one
        authentication object, so cached tokens are reused."""
        if self._auth is None:
            self._auth = trino.auth.OAuth2Authentication(
                redirect_auth_url_handler=trino.auth.CompositeRedirectHandler([_oauth2_redirect])
            )
        return None, self._auth

    def ping(self, client: "TrinoClient") -> None:
        """The identity check, ``SELECT current_user``, as the user who signed in."""
        client.current_user()


def _oauth2_redirect(url: str) -> None:
    """Open the login URL and log it to stderr, never the stdio protocol channel."""
    logging.getLogger(__name__).warning("Open this URL to authenticate with Trino: %s", url)
    webbrowser.open_new(url)


class ImpersonationIdentity(ServiceIdentity):
    """``impersonation``: the server authenticates as ``TRINO_USER`` and Trino runs each
    query as the verified caller, under an impersonation rule only that account has."""

    def describe(self) -> list[str]:
        """The server's account and the rule Trino needs; refuses to start without https,
        without a credential for the account, or with a door that admits unverified callers."""
        cfg = self._config
        _require_verified_callers(cfg)
        if cfg.trino_http_scheme != "https":
            raise ValueError("TRINO_IDENTITY_MODE=impersonation requires TRINO_HTTP_SCHEME=https")
        secret, auth = _server_account(cfg)
        if auth is None:
            raise ValueError(
                "TRINO_IDENTITY_MODE=impersonation needs the server's own Trino account to "
                "authenticate: set TRINO_PASSWORD, or TRINO_CLIENT_CERT and TRINO_CLIENT_KEY"
            )
        return [
            f"trino identity: the verified caller, impersonated by {cfg.trino_user} ({secret}); "
            f"Trino must allow only {cfg.trino_user} to impersonate"
        ]

    def connection(self, user: Optional[str]) -> tuple[str, Any]:
        """The verified caller, with the server account's authentication."""
        cfg = self._config
        return _verified_caller(cfg, user), _server_account(cfg)[1]

    def ping(self, client: "TrinoClient") -> None:
        """A bounded ``SELECT 1`` as the server's own account, impersonating no one."""
        client.query("SELECT 1", user=self._config.trino_user)


def trino_info(config: Config, verify: Any) -> None:
    """Ask Trino's public ``/v1/info`` (no identity needed) whether it has finished starting,
    within the readiness probe's budget when one runs, `INFO_TIMEOUT_SECONDS` otherwise."""
    r = httpx.get(
        f"{config.trino_http_scheme}://{config.trino_host}:{config.trino_port}/v1/info",
        verify=verify,
        timeout=probe_timeout() or INFO_TIMEOUT_SECONDS,
    )
    if r.status_code != 200:
        raise TrinoNotReady("trino_unavailable", f"Trino /v1/info: HTTP {r.status_code}")
    if r.json().get("starting", False):
        raise TrinoNotReady("trino_starting", "Trino is starting")


class JwtIdentity:
    """``jwt``: Trino receives, for the verified caller, a token the server obtained by
    token exchange; never the caller's own."""

    def __init__(self, config: Config, exchange: Optional[TokenExchange] = None) -> None:
        """Keep the core's settings and the token exchange (built from them by default)."""
        self._config = config
        self._exchange = exchange if exchange is not None else TokenExchange(config)

    def trino_token(self, bearer: str) -> str:
        """The token Trino receives for the caller: the caller's verified bearer, exchanged
        at the identity provider for one whose audience is Trino. An extension may override
        it to obtain that token another way; it must never return ``bearer`` itself."""
        return self._exchange.token_for(bearer)

    def describe(self) -> list[str]:
        """What the mode sends Trino; refuses to start over plain http, without the token
        exchange's settings, or with a door that admits unverified callers."""
        cfg = self._config
        _require_verified_callers(cfg)
        if cfg.trino_http_scheme != "https":
            raise ValueError("TRINO_IDENTITY_MODE=jwt requires TRINO_HTTP_SCHEME=https")
        return [
            "trino identity: the verified caller, with a token for Trino obtained by token "
            "exchange; the caller's own token goes to the identity provider for the "
            "exchange, never to Trino",
            *self._exchange.describe(),
        ]

    def connection(self, user: Optional[str]) -> tuple[str, Any]:
        """The caller and a token for Trino; refused over http or without a verified caller."""
        cfg = self._config
        bearer = current_bearer()
        if cfg.trino_http_scheme != "https":
            raise ValueError("TRINO_IDENTITY_MODE=jwt requires TRINO_HTTP_SCHEME=https")
        if not bearer:
            raise PermissionError(
                "TRINO_IDENTITY_MODE=jwt and the request carries no verified bearer: "
                "refusing to fall back to TRINO_USER"
            )
        caller = _verified_caller(cfg, user)
        return caller, trino.auth.JWTAuthentication(self.trino_token(bearer))

    def ping(self, client: "TrinoClient") -> None:
        """No identity of its own to query with: ask Trino's public ``/v1/info``."""
        trino_info(self._config, verify_setting(self._config))


def resolve_identity(config: Config, extensions: Sequence["Extension"] = ()) -> IdentityMode:
    """The identity mode ``TRINO_IDENTITY_MODE`` names, checked: the core's ``jwt``,
    ``impersonation``, ``oauth2`` and ``service``, or an extension's. Raises ValueError, naming the
    modes on offer, when none matches."""
    modes: dict[str, IdentityMode] = {
        "service": ServiceIdentity(config),
        "jwt": JwtIdentity(config),
        "impersonation": ImpersonationIdentity(config),
        "oauth2": OAuth2Identity(config),
    }
    for ext in extensions:
        modes.update(ext.identity_modes())
    mode = modes.get(config.trino_identity_mode)
    if mode is None:
        raise ValueError(
            f"TRINO_IDENTITY_MODE {config.trino_identity_mode!r}: expected one of "
            f"{tuple(sorted(modes))}"
        )
    mode.describe()
    return mode


def every_row(query: Callable[[str], dict], sql: str, limit: int = 0) -> list:
    """Every row of the ordered statement ``sql``, or its first ``limit`` rows when ``limit`` > 0.

    The row cap (``TRINO_MAX_ROWS``) bounds what an agent reads, not what the server
    needs to know: an extension reading every column of a wide table, or every comment
    of a schema. Such a reader goes on from the next row (``OFFSET``) as long as
    ``query`` says a page was cut (``truncated``), so no row is lost to the cap, and it
    never asks past ``limit``. ``sql`` must be ordered (``ORDER BY``) for each page to
    follow the last; a cut page that brings nothing ends the reading.
    """
    rows: list = []
    read = 0
    while True:
        clauses = [f"OFFSET {read}"] if read else []
        if limit > 0:
            clauses.append(f"LIMIT {limit - read}")
        res = query(" ".join([sql, *clauses]))
        page = res.get("rows", [])
        read += len(page)
        rows += [r for r in page if r]
        if not (res.get("truncated") and page) or 0 < limit <= read:
            return rows


class TrinoClient:
    """Wraps the Trino connection. `query` returns {columns, rows, row_count,
    truncated}, capped at `config.max_rows`. `user` is the verified caller's subject,
    handed to the identity mode, which decides who Trino sees; `metrics`, when given,
    records queries, errors and latency."""

    def __init__(
        self,
        config: Config,
        metrics: Any = None,
        *,
        identity: Optional[IdentityMode] = None,
        tags: Optional[Callable[[], list[str]]] = None,
    ) -> None:
        """Keep ``config``, an optional ``metrics``, the ``identity`` mode (by default
        the one ``TRINO_IDENTITY_MODE`` names among the core's, checked here, so a
        server that could not serve it never starts) and ``tags``, the client tags of
        a query run now. Nothing connects until ``query``."""
        self._config = config
        self._metrics = metrics
        self._identity = identity if identity is not None else resolve_identity(config)
        self._tags = tags
        quiet_unverified_trino(config)

    def ping(self, timeout: float = INFO_TIMEOUT_SECONDS) -> None:
        """Readiness, as the identity mode checks it, every query and request of it within
        ``timeout`` seconds; its queries stay out of the query metrics."""
        token = _probing.set(timeout)
        try:
            self._identity.ping(self)
        finally:
            _probing.reset(token)

    def _connect(
        self,
        user: Optional[str] = None,
        connection: Optional[tuple] = None,
        budget: float = 0.0,
        trace: Optional[dict[str, str]] = None,
    ) -> tuple[Any, Optional[str]]:
        """A connection for one query run for ``user``, and the Trino user it sends (None:
        Trino names the user it authenticated). With a ``budget`` above 0, one request to
        Trino waits at most that budget, and the client makes only the attempts that fit in
        it: every attempt at a Trino that does not answer ends within the budget. ``trace``,
        when given, holds the ``traceparent`` of the query's span, sent along."""
        cfg = self._config
        request_timeout, attempts = cfg.trino_request_timeout, _ATTEMPTS
        if budget > 0:
            request_timeout = min(request_timeout, budget)
            attempts = max(1, min(_ATTEMPTS, int(budget // request_timeout)))
        trino_user, auth = connection if connection is not None else self._identity.connection(user)
        tags = (
            call_tags(cfg)
            + (self._tags() if self._tags is not None else [])
            + list(_query_tags.get())
        )
        return trino.dbapi.connect(
            host=cfg.trino_host,
            port=cfg.trino_port,
            user=trino_user,
            catalog=cfg.trino_catalog,
            http_scheme=cfg.trino_http_scheme,
            auth=auth,
            verify=verify_setting(cfg),
            request_timeout=request_timeout,
            max_attempts=attempts,
            source=cfg.trino_source or cfg.server_name,
            client_tags=tags or None,
            http_headers={**call_headers(cfg), **(trace or {})},
        ), trino_user

    def _time_budget(self, timeout: float = 0.0) -> tuple[float, Optional[ToolCall]]:
        """Seconds the next query may run (0: Trino's own limit), and the tool call whose
        deadline sets them when what is left of it is shorter than the query's own budget:
        ``TRINO_QUERY_TIMEOUT_SECONDS``, lowered by ``timeout`` when above 0. Past the
        call's deadline, no query starts."""
        budget = self._config.query_timeout_seconds
        probe = _probing.get()
        if probe:
            timeout = min(timeout, probe) if timeout > 0 else probe
        if timeout > 0:
            budget = min(budget, timeout) if budget > 0 else timeout
        allowed = time_allowed(budget)
        return allowed, (current_call() if allowed != budget else None)

    def _fetch(
        self,
        cursor: Any,
        sql: str,
        params: Any,
        limit: int,
        budget: float,
        call: Optional[ToolCall],
        cancel: Optional[Cancellation] = None,
        stopping: Optional[Cancellation] = None,
    ) -> list:
        """Execute and read up to ``limit`` rows, within ``budget`` seconds when above 0;
        ``call`` is the tool call whose deadline sets that budget, if it does.

        Past the budget there is no answer, however the query ended: cancelled while it ran
        (the fetch fails), or not yet named by Trino when the budget ran out (a cancel then
        has nothing to stop, so it is tried again until Trino names the query, which the
        Trino client's ``execute`` waits on until the first rows), or its last page read
        just as the budget ran out. ``cancel``, when given, stops it the same way, at once,
        and it then raises `QueryCancelled`, never the call's error. ``stopping``, the
        cancellation of the tool call the query runs for, stops it the same way: the server
        that stops cancels it so (`CallGate.cancel_all`)."""
        if budget <= 0 and cancel is None and stopping is None:
            cursor.execute(sql, params)
            return cursor.fetchmany(limit)
        expired, done, cancelled = threading.Event(), threading.Event(), threading.Event()
        executing = threading.Event()

        def expire() -> None:
            expired.set()
            # DELETE on the query: Trino stops it, the fetch below fails. A query not yet
            # named cannot be stopped: try again until it is, or until the statement is over,
            # which its POST and the client's retries bound.
            while not done.is_set():
                named = cursor.query_id is not None
                cursor.cancel()
                if named:
                    return
                done.wait(_RECANCEL_SECONDS)

        def over() -> TimeoutError:
            if call is not None:
                return call.timed_out()
            return TimeoutError(
                f"the query exceeded its time budget of {budget:g} s and was cancelled"
            )

        def stop() -> None:
            # Before its statement starts, a query only learns it is cancelled: it then
            # stops itself, and no cancel is sent for a statement Trino was never asked.
            cancelled.set()
            if executing.is_set():
                expire()

        def stopped() -> Exception:
            return QueryCancelled("the query was cancelled") if cancelled.is_set() else over()

        timer = threading.Timer(budget, expire) if budget > 0 else None
        if timer is not None:
            timer.daemon = True
            timer.start()
        forgets = [c.watch(stop) for c in (cancel, stopping) if c is not None]

        def forget() -> None:
            for one in forgets:
                one()

        executing.set()
        if cancelled.is_set():
            # Cancelled before its statement: by the time the signal was watched, or as it
            # starts. Whichever of the two sees the other, the statement is never sent.
            done.set()
            forget()
            if timer is not None:
                timer.cancel()
            raise QueryCancelled("the query was cancelled before it started")
        try:
            cursor.execute(sql, params)
            rows = [] if expired.is_set() else cursor.fetchmany(limit)
        except Exception as exc:
            if expired.is_set():
                raise stopped() from exc
            raise
        finally:
            done.set()
            forget()
            if timer is not None:
                timer.cancel()
        if expired.is_set():
            with contextlib.suppress(Exception):
                cursor.cancel()  # Trino has named the query by now: stop what is left of it
            raise stopped()
        return rows

    def _run(
        self,
        sql: str,
        user: Optional[str],
        params: Any,
        limit: int,
        timeout: float,
        connection: Optional[tuple] = None,
        cancel: Optional[Cancellation] = None,
    ) -> dict:
        running = current_call()
        stopping = running.cancellation if running is not None else None
        if any(c is not None and c.is_set() for c in (cancel, stopping)):
            raise QueryCancelled("the query was cancelled before it started")
        budget, call = self._time_budget(timeout)
        # A span for a query of a tool call, never for a readiness probe; it names the table
        # of the statement the tool noted for the caller, when this query runs it and it
        # names one table only.
        traced = running is not None and _probing.get() is None
        table = None
        if (
            running is not None
            and running.sql_sha256 == sql_digest(sql)
            and len(running.tables) == 1
        ):
            table = running.tables[0]
        with spans.trino_span(self._config, sql, table, traced=traced) as span:
            rows, cursor = self._send(
                sql, user, params, limit, budget, call, connection, cancel, span
            )
        truncated = len(rows) > limit
        if truncated:
            # The caller gets `limit` rows; the rest of the query is not left running.
            with contextlib.suppress(Exception):
                cursor.cancel()
            rows = rows[:limit]
        columns = [d[0] for d in cursor.description] if cursor.description else []
        return {
            "columns": columns,
            "rows": [list(r) for r in rows],
            "row_count": len(rows),
            "truncated": truncated,
        }

    def _send(
        self,
        sql: str,
        user: Optional[str],
        params: Any,
        limit: int,
        budget: float,
        call: Optional[ToolCall],
        connection: Optional[tuple],
        cancel: Optional[Cancellation],
        span: Optional[spans.TrinoSpan],
    ) -> tuple[list, Any]:
        """Send ``sql`` and read up to ``limit`` + 1 rows: the rows and the cursor. ``span``,
        when given, sends Trino its ``traceparent`` and records how the query ended."""
        running = current_call()
        stopping = running.cancellation if running is not None else None
        conn, sent = self._connect(
            user, connection, budget, span.headers if span is not None else None
        )
        text = commented(self._config, sql)
        # The statement the tool noted for the caller is now the text sent, comment included.
        if text != sql and running is not None and running.sql_sha256 == sql_digest(sql):
            note(sql=text)
        cursor = conn.cursor()
        rows: Optional[list] = None
        failure: Optional[BaseException] = None
        try:
            rows = self._fetch(cursor, text, params, limit + 1, budget, call, cancel, stopping)
        except BaseException as exc:
            failure = exc
            raise
        finally:
            # The call's record keeps the id Trino gave the query, failed or not, and the
            # user Trino saw: the one sent, or, when none was (oauth2), the one it named.
            query_id = getattr(cursor, "query_id", None)
            note(
                query_id=query_id if isinstance(query_id, str) else None,
                trino_user=sent or user,
            )
            if span is not None:
                span.ended(query_id, None if rows is None else min(len(rows), limit), failure)
        return rows, cursor

    def query(
        self,
        sql: str,
        user: Optional[str] = None,
        params: Any = None,
        *,
        max_rows: int = 0,
        row_limit: int = 0,
        timeout: float = 0.0,
        cancel: Optional[Cancellation] = None,
    ) -> dict:
        """Run ``sql`` for ``user`` through the identity mode: columns, rows, row_count,
        and truncated when more rows existed. ``max_rows`` lowers the server's cap, never raises it.

        ``row_limit``, above 0, replaces the server's cap for this query: it is meant for
        the metadata reads the server builds itself, never for an agent's SQL. ``timeout``,
        above 0, lowers this query's time budget: the shortest of it,
        ``TRINO_QUERY_TIMEOUT_SECONDS`` and what is left of the call wins. A query stopped
        by its own ``timeout`` raises a plain ``TimeoutError`` and leaves the call alive; one
        stopped by the call's deadline raises the call's ``CallTimeout``. ``cancel`` stops it at
        once, in Trino too, when its caller no longer needs it (`QueryCancelled`).
        """
        cap = row_limit if row_limit > 0 else self._config.max_rows
        limit = min(max_rows, cap) if max_rows > 0 else cap
        if self._metrics is None or _probing.get() is not None:
            return self._run(sql, user, params, limit, timeout, cancel=cancel)
        self._metrics.queries.inc()
        start = time.perf_counter()
        try:
            return self._run(sql, user, params, limit, timeout, cancel=cancel)
        except Exception:
            self._metrics.errors.inc()
            raise
        finally:
            self._metrics.duration.observe(time.perf_counter() - start)

    def current_user(self) -> str:
        """The user Trino authenticated, by ``SELECT current_user`` on the sign-in
        connection of ``oauth2``: the one query that runs before a caller is bound.

        Raises ValueError for any other identity mode, which knows its caller before
        Trino does, and PermissionError when Trino names nobody."""
        if not isinstance(self._identity, OAuth2Identity):
            raise ValueError(
                f"TRINO_IDENTITY_MODE={self._config.trino_identity_mode} does not sign in "
                f"to Trino: only oauth2 asks Trino who the user is"
            )
        rows = self._run("SELECT current_user", None, None, 1, 0.0, self._identity.sign_in())
        subject = rows["rows"][0][0] if rows["rows"] and rows["rows"][0] else None
        if not isinstance(subject, str) or not subject.strip():
            raise PermissionError("Trino OAuth2 returned no authenticated user")
        return subject
