"""One exchange with the identity provider, bounded in time and in size whatever it answers.

The timeout of an HTTP client bounds the silence between two bytes, never the exchange: a server
that sends one byte from time to time holds its caller without end. Here the whole exchange has
one deadline, the headers of the answer included: once it has passed, the socket is shut down,
the read it was in ends, and the exchange raises ``TimeoutError``. An answer is read up to
`MAX_ANSWER_BYTES`, then refused (`AnswerTooLarge`).

`read_json` reads the issuer's keys (`akko_mcp_trino.auth`), `post_form` sends a token exchange
(`akko_mcp_trino.token_exchange`).
"""

from __future__ import annotations

import contextlib
import functools
import http.client
import json
import socket
import threading
import urllib.error
import urllib.request
from typing import Any, Mapping, Optional, Union

import httpx

# The most an identity provider's answer may weigh: a JWKS or a token answer is a few KiB.
MAX_ANSWER_BYTES = 1024 * 1024


class AnswerTooLarge(Exception):
    """The answer is larger than `MAX_ANSWER_BYTES`: it is not read further."""

    def __init__(self) -> None:
        """The same message whatever the answer."""
        super().__init__(f"the answer is larger than {MAX_ANSWER_BYTES} bytes")


class Deadline:
    """The end of one exchange, ``seconds`` after it starts (never, when None): the socket it
    was given last is shut down, which ends any read under way in another thread, and the block
    raises ``TimeoutError``."""

    def __init__(self, seconds: Optional[float]) -> None:
        """Nothing runs before the block is entered."""
        self._seconds = seconds
        self._lock = threading.Lock()
        self._socket: Optional[socket.socket] = None
        self._passed = False
        self._timer: Optional[threading.Timer] = None

    def __enter__(self) -> "Deadline":
        """Start the count."""
        if self._seconds is not None:
            self._timer = threading.Timer(self._seconds, self.cut)
            self._timer.daemon = True
            self._timer.start()
        return self

    def __exit__(self, _type: Any, exc: Any, _traceback: Any) -> None:
        """Stop the count; past the deadline, whatever the exchange gave is an incomplete
        answer."""
        if self._timer is not None:
            self._timer.cancel()
        if self._passed:
            raise TimeoutError(f"no complete answer within {self._seconds:g} s") from exc

    def watch(self, sock: socket.socket) -> None:
        """The socket the exchange uses from now on (shut down at once past the deadline)."""
        with self._lock:
            self._socket = sock
            if self._passed:
                _shut(sock)

    def cut(self) -> None:
        """End the exchange now."""
        with self._lock:
            self._passed = True
            if self._socket is not None:
                _shut(self._socket)

    def trace(self, _event: str, info: Mapping[str, Any]) -> None:
        """The ``trace`` extension of httpx: each connection opened, then wrapped in TLS, is
        the one to shut down."""
        extra = getattr(info.get("return_value"), "get_extra_info", None)
        sock = extra("socket") if extra is not None else None
        if isinstance(sock, socket.socket):
            self.watch(sock)


def _shut(sock: socket.socket) -> None:
    """Shut ``sock`` down under TLS too, never close it: its number would be given to another
    connection while a thread still reads it."""
    with contextlib.suppress(OSError):  # closed already, or replaced by its TLS wrapper
        socket.socket.shutdown(sock, socket.SHUT_RDWR)


class _Watched:
    """Mixed in an ``http.client`` connection: its deadline hears each socket it sets, from the
    TCP connection on, a proxy's answer and the TLS handshake included."""

    def __init__(self, deadline: Deadline, host: str, **options: Any) -> None:
        self._deadline = deadline
        super().__init__(host, **options)  # type: ignore[call-arg]

    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        if name == "sock" and value is not None:
            self._deadline.watch(value)


class _HTTPConnection(_Watched, http.client.HTTPConnection):
    pass


class _HTTPSConnection(_Watched, http.client.HTTPSConnection):
    pass


class _HTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, deadline: Deadline) -> None:
        super().__init__()
        self._deadline = deadline

    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(functools.partial(_HTTPConnection, self._deadline), req)  # type: ignore[arg-type]


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, deadline: Deadline) -> None:
        super().__init__()
        self._deadline = deadline

    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(functools.partial(_HTTPSConnection, self._deadline), req)  # type: ignore[arg-type]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_: Any) -> None:
        """Follow nothing: the address configured is the one that answers."""
        return None


def read_json(url: str, timeout: float) -> Any:
    """The JSON document at ``url`` (http or https, the system's certificate authorities, no
    redirect), read in ``timeout`` seconds in all; raises on anything else."""
    with Deadline(timeout) as deadline:
        opener = urllib.request.build_opener(
            _NoRedirect(), _HTTPHandler(deadline), _HTTPSHandler(deadline)
        )
        try:
            with opener.open(url, timeout=timeout) as response:
                body = response.read(MAX_ANSWER_BYTES + 1)
        except urllib.error.HTTPError as exc:
            exc.close()
            raise
    if len(body) > MAX_ANSWER_BYTES:
        raise AnswerTooLarge()
    return json.loads(body)


def post_form(
    url: str,
    *,
    data: Mapping[str, str],
    auth: tuple[str, str],
    verify: Union[bool, str],
    timeout: Optional[float],
) -> httpx.Response:
    """The answer to the form ``data`` posted to ``url``, like ``httpx.post``, but in
    ``timeout`` seconds in all (no limit when None) and no larger than `MAX_ANSWER_BYTES`."""
    body = bytearray()
    with Deadline(timeout) as deadline, httpx.Client(verify=verify, timeout=timeout) as client:
        with client.stream(
            "POST", url, data=data, auth=auth, extensions={"trace": deadline.trace}
        ) as response:
            for piece in response.iter_bytes():
                body += piece
                if len(body) > MAX_ANSWER_BYTES:
                    raise AnswerTooLarge()
    return httpx.Response(response.status_code, content=bytes(body))
