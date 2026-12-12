"""OAuth 2.0 Token Exchange (RFC 8693): a token for Trino, never the caller's own.

The MCP authorization specification forbids token passthrough: a token issued
for this server must not be sent on to another service. In the ``jwt`` identity
mode the server therefore acts as an OAuth client of the identity provider. It
presents the caller's verified token (``subject_token``) with its own client
credentials and asks for an access token whose audience is Trino; Trino verifies
that token and runs the query as the user it names. The caller's token goes only
to the identity provider's token endpoint (``TRINO_TOKEN_EXCHANGE_URL``), never to
Trino, and a token for Trino never reaches the caller.

Exchanged tokens are kept in memory, keyed by a hash of the caller's token,
until shortly before they expire, so a tool call that runs several queries asks
the identity provider once, and so do calls that arrive together. Nothing here
logs a token or puts one in an error.
"""

from __future__ import annotations

import hashlib
import threading
import time
from concurrent.futures import Future
from typing import Any, Callable, Optional, Union

import httpx

from .audit import time_allowed
from .bounded_http import AnswerTooLarge, post_form
from .config import Config

GRANT_TYPE = "urn:ietf:params:oauth:grant-type:token-exchange"
ACCESS_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"
# An exchanged token is used until this many seconds before it expires.
_EXPIRY_MARGIN_SECONDS = 30.0
# Exchanged tokens kept at most; the oldest goes first.
_CACHE_SIZE = 1024

# Without a request timeout, how long an exchange under way is joined before another is sent.
_JOIN_SECONDS = 30.0
NO_ANSWER = "the identity provider did not answer the token exchange within {:g} s"


class _Flight:
    """One exchange under way: its ``answer``, and the time ``until`` which others join it."""

    def __init__(self, until: float) -> None:
        """Nothing has answered yet."""
        self.until = until
        self.answer: Future[str] = Future()


def tls_verify(value: str) -> Union[bool, str]:
    """A verification setting as httpx takes it: True, False, or a CA bundle path."""
    v = value.strip()
    if v.lower() == "true":
        return True
    if v.lower() == "false":
        return False
    return v


class TokenExchange:
    """Exchanges a caller's verified token for a token whose audience is Trino.

    ``post`` (`akko_mcp_trino.bounded_http.post_form` by default: the whole exchange, whatever
    the identity provider sends, within ``TRINO_REQUEST_TIMEOUT_SECONDS``, and an answer of
    bounded size) and ``clock`` are injectable, so the class is testable without a network."""

    def __init__(
        self,
        config: Config,
        *,
        post: Optional[Callable[..., Any]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Keep the exchange settings; nothing is sent until ``token_for``."""
        self._config = config
        self._post = post or post_form
        self._clock = clock
        self._timeout = max(0.0, config.trino_request_timeout)
        self._cache: dict[str, tuple[str, float]] = {}
        self._flights: dict[str, _Flight] = {}
        self._lock = threading.Lock()

    def describe(self) -> list[str]:
        """Lines ``--check`` prints, never the secret; raises ValueError on a setting the
        exchange cannot work with, so the server refuses to start."""
        cfg = self._config
        missing = [
            name
            for name, value in (
                ("TRINO_TOKEN_EXCHANGE_URL", cfg.token_exchange_url),
                ("TRINO_TOKEN_EXCHANGE_CLIENT_ID", cfg.token_exchange_client_id),
                ("TRINO_TOKEN_EXCHANGE_CLIENT_SECRET", cfg.token_exchange_client_secret),
                ("TRINO_TOKEN_EXCHANGE_AUDIENCE", cfg.token_exchange_audience),
            )
            if not value
        ]
        if missing:
            raise ValueError(
                f"TRINO_IDENTITY_MODE=jwt obtains a token for Trino by token exchange "
                f"(RFC 8693) and needs {', '.join(missing)}; if the identity provider "
                f"cannot exchange tokens, set TRINO_IDENTITY_MODE=impersonation"
            )
        if not cfg.token_exchange_url.lower().startswith("https://"):
            raise ValueError("TRINO_TOKEN_EXCHANGE_URL must be https: it carries a client secret")
        scope = f", scope {cfg.token_exchange_scope}" if cfg.token_exchange_scope else ""
        return [
            f"token exchange: {cfg.token_exchange_url} as client {cfg.token_exchange_client_id} "
            f"(secret set), audience {cfg.token_exchange_audience}{scope}"
        ]

    def token_for(self, subject_token: str) -> str:
        """A token for Trino on behalf of the holder of ``subject_token``, from the cache
        while it is valid; raises PermissionError when the identity provider refuses.

        One exchange runs at a time for one caller's token: the calls that need it meanwhile
        wait for its answer, a refusal or a failure included, each no longer than what is left
        of its own budget. A failure is told to those who waited and never kept: the next call
        asks the identity provider again."""
        key = hashlib.sha256(subject_token.encode()).hexdigest()
        with self._lock:
            now = self._clock()
            cached = self._cache.get(key)
            if cached is not None and cached[1] > now:
                return cached[0]
            allowed = time_allowed(self._timeout)
            flight = self._flights.get(key)
            # One that outlived its time hangs where no timeout reaches: nobody joins it.
            mine = flight is None or now >= flight.until
            if flight is None or mine:
                flight = self._flights[key] = _Flight(now + (self._timeout or _JOIN_SECONDS))
        if mine:
            self._start(key, flight, subject_token, now)
        try:
            return flight.answer.result(allowed or None)
        except TimeoutError:  # this call waited long enough; the exchange may still end
            pass
        time_allowed(self._timeout)  # raises when the call's own budget is what ran out
        raise httpx.ReadTimeout(NO_ANSWER.format(allowed))

    def _start(self, key: str, flight: "_Flight", subject_token: str, now: float) -> None:
        """Exchange ``subject_token`` in a thread of its own: the call that asked first may
        leave, the others still get the answer."""

        def run() -> None:
            try:
                token, lifetime = self._exchange(subject_token)
            except Exception as exc:  # noqa: BLE001 - raised again in each call that waits
                self._land(key, flight)
                flight.answer.set_exception(exc)
                return
            self._land(key, flight, token, now, now + lifetime - _EXPIRY_MARGIN_SECONDS)
            flight.answer.set_result(token)

        try:
            threading.Thread(target=run, name="mcp-exchange", daemon=True).start()
        except RuntimeError:  # no thread to spare: exchanged here
            run()

    def _land(
        self, key: str, flight: "_Flight", token: str = "", now: float = 0.0, until: float = 0.0
    ) -> None:
        """End ``flight``, and keep its ``token`` ``until`` shortly before it expires."""
        with self._lock:
            if self._flights.get(key) is flight:
                del self._flights[key]
            if not token:
                return
            for k in [k for k, (_, end) in self._cache.items() if end <= now]:
                del self._cache[k]
            while len(self._cache) >= _CACHE_SIZE:
                del self._cache[next(iter(self._cache))]
            if until > now:
                self._cache[key] = (token, until)

    def _exchange(self, subject_token: str) -> tuple[str, float]:
        cfg = self._config
        data = {
            "grant_type": GRANT_TYPE,
            "subject_token": subject_token,
            "subject_token_type": ACCESS_TOKEN_TYPE,
            "requested_token_type": ACCESS_TOKEN_TYPE,
            "audience": cfg.token_exchange_audience,
        }
        if cfg.token_exchange_scope:
            data["scope"] = cfg.token_exchange_scope
        try:
            r = self._post(
                cfg.token_exchange_url,
                data=data,
                auth=(cfg.token_exchange_client_id, cfg.token_exchange_client_secret),
                verify=tls_verify(cfg.token_exchange_verify),
                timeout=self._timeout or None,
            )
        except TimeoutError as exc:
            raise httpx.ReadTimeout(NO_ANSWER.format(self._timeout)) from exc
        except AnswerTooLarge as exc:
            raise PermissionError(
                f"the identity provider's answer to the token exchange is refused: {exc}"
            ) from exc
        try:
            body = r.json()
        except ValueError:
            body = {}
        if r.status_code != 200 or not isinstance(body, dict) or not body.get("access_token"):
            error = body.get("error", "") if isinstance(body, dict) else ""
            raise PermissionError(
                f"the identity provider refused to exchange the caller's token for a Trino "
                f"token (HTTP {r.status_code}{', ' + str(error) if error else ''})"
            )
        try:
            lifetime = float(body.get("expires_in", 0))
        except (TypeError, ValueError):
            lifetime = 0.0
        return str(body["access_token"]), lifetime
