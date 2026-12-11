"""The HTTP exchanges of one Trino query, bounded whatever Trino, or a proxy before it, does.

The Trino client bounds the silence between two bytes of an answer; it bounds neither how long
an answer takes in all, nor its size, nor the ``Retry-After`` a gateway asks for, and it goes
on reading a query whose cancel failed. Each of these held a tool call's slot, or the memory of
the process, past every budget of the call. `TrinoSession` is the HTTP session the server gives
the Trino client for one query:

* ``stop`` ends the query on this side at once: no further page is asked for, whatever becomes
  of its cancel in Trino (`Stopped`);
* a page is read piece by piece, never past the query's deadline nor past ``max_page_bytes``
  once decompressed (`PageTooLarge`);
* Trino is asked for small pages (``targetResultSize``): an answer to an agent is small, and what
  a page holds is paid several times over once parsed. A page past `BIG_PAGE_BYTES`, which only a
  very large row makes, is read by `BIG_QUERIES` queries at once in the process, no more;
* a ``Retry-After`` longer than the query has left (`RETRY_AFTER_SECONDS` without a budget), or
  that is no number of seconds, is not waited for;
* with https configured, the ``nextUri`` of an answer is followed over https only
  (`ClearTextRefused`): the server's credentials go with each request;
* a cancel (``DELETE``) is sent once, within ``TRINO_CANCEL_TIMEOUT_SECONDS``, and a failure raises
  `CancelFailed` at once: whoever cancels decides whether to try again;
* an answer that is not Trino's (the HTML of a proxy, a page cut short) raises
  `UnreadableAnswer`, which says nothing about the statement.
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any, Optional
from urllib.parse import urlencode, urlsplit

import requests
from urllib3.exceptions import HTTPError

# The pages an answer is asked in. Trino makes a page of at least one row, whatever its size.
TARGET_PAGE = "1MB"
# The most bytes of one page, decompressed (``TRINO_MAX_PAGE_BYTES``).
DEFAULT_MAX_PAGE_BYTES = 32 * 1024 * 1024
# Past this size, a page is one of the few the process reads at once.
BIG_PAGE_BYTES = 4 * 1024 * 1024
BIG_QUERIES = 2
RETRY_AFTER_SECONDS = 10.0
# How long one cancel is waited for (``TRINO_CANCEL_TIMEOUT_SECONDS``): a call may wait for it.
DEFAULT_CANCEL_SECONDS = 2.0
# A cancel that failed is sent again after each of these pauses, then Trino's own timeout of an
# abandoned query ends it.
CANCEL_PAUSES = (0.5, 1.0, 2.0, 4.0, 8.0)
_PIECE = 64 * 1024

_big = threading.BoundedSemaphore(BIG_QUERIES)


class Stopped(Exception):
    """The query was stopped on this side: nothing more of it is read."""


class ClearTextRefused(OSError):
    """Trino named its next page over plain http while https is configured."""


class PageTooLarge(ValueError):
    """One page of an answer is larger than the server reads: the statement must ask for less."""


class UnreadableAnswer(OSError):
    """What answered does not speak Trino's protocol."""


class CancelFailed(Exception):
    """Trino did not confirm the cancel of a query."""


class TrinoSession(requests.Session):
    """The HTTP session of one query, given to the Trino client (see the module's docstring)."""

    def __init__(
        self,
        scheme: str = "http",
        *,
        budget: float = 0.0,
        max_page_bytes: int = DEFAULT_MAX_PAGE_BYTES,
        cancel_seconds: float = DEFAULT_CANCEL_SECONDS,
    ) -> None:
        """Bound the exchanges to ``budget`` seconds from now when above 0, a page to
        ``max_page_bytes`` and a cancel to ``cancel_seconds``; ``scheme`` is the one
        configured for Trino."""
        super().__init__()
        self._https = scheme == "https"
        self._deadline = time.monotonic() + budget if budget > 0 else None
        self._max_page = max_page_bytes
        self._stopped = threading.Event()
        self._holds_big = False
        self._cancel_seconds = cancel_seconds

    def stop(self) -> None:
        """Read nothing more of the query; only its cancel is still sent."""
        self._stopped.set()

    def close(self) -> None:
        """Give back the place of a query of large pages, then close the connections."""
        if self._holds_big:
            self._holds_big = False
            _big.release()
        super().close()

    def _left(self) -> Optional[float]:
        return None if self._deadline is None else self._deadline - time.monotonic()

    def spent(self) -> bool:
        """Whether the query's time is over, or as good as."""
        left = self._left()
        return left is not None and left <= 0.05

    def _check(self) -> None:
        left = self._left()
        if self._stopped.is_set() or (left is not None and left <= 0):
            raise Stopped("the query was stopped")

    def request(self, method: Any, url: Any, *args: Any, **kwargs: Any) -> requests.Response:
        """Send one request of the query, within its bounds."""
        if self._https and urlsplit(str(url)).scheme != "https":
            raise ClearTextRefused(
                "Trino names its next page over http while TRINO_HTTP_SCHEME is https: the "
                "server does not send its credentials in clear. Behind a proxy that ends TLS, "
                "set http-server.process-forwarded=true in Trino"
            )
        if str(method).upper() == "DELETE":
            return self._cancel(method, url, *args, **kwargs)
        self._check()
        left, timeout = self._left(), kwargs.get("timeout")
        if left is not None and isinstance(timeout, (int, float)):
            # A request sent late waits for Trino only as long as the query has left.
            kwargs["timeout"] = min(timeout, max(left, 0.001))
        if str(method).upper() == "GET":
            url = f"{url}{'&' if '?' in str(url) else '?'}" + urlencode(
                {"targetResultSize": TARGET_PAGE}
            )
        kwargs["stream"] = True
        response = super().request(method, url, *args, **kwargs)
        try:
            # An authentication that answered a challenge may have read it already.
            if not response._content_consumed:  # type: ignore[attr-defined]
                response._content = self._body(response)
                response._content_consumed = True  # type: ignore[attr-defined]
        except HTTPError as exc:
            raise requests.exceptions.ConnectionError(exc) from exc
        finally:
            response.close()
        self._bound_retry_after(response)
        if response.status_code == 200:
            _readable(response.content)
        return response

    def _cancel(self, method: Any, url: Any, *args: Any, **kwargs: Any) -> requests.Response:
        kwargs["timeout"] = self._cancel_seconds
        try:
            response = super().request(method, url, *args, **kwargs)
        except requests.exceptions.RequestException as exc:
            raise CancelFailed(type(exc).__name__) from exc
        if response.status_code != requests.codes.no_content:
            raise CancelFailed(f"HTTP {response.status_code}")
        return response

    def _body(self, response: requests.Response) -> bytes:
        """The body, decompressed, read while the query may go on."""
        pieces: list[bytes] = []
        size = 0
        while piece := response.raw.read1(_PIECE, decode_content=True):
            self._check()
            size += len(piece)
            if size > self._max_page:
                raise PageTooLarge(
                    f"one page of Trino's answer is larger than {self._max_page} bytes "
                    "(TRINO_MAX_PAGE_BYTES): select fewer or shorter columns"
                )
            if size > BIG_PAGE_BYTES and not self._holds_big:
                self._wait_big()
            pieces.append(piece)
        return b"".join(pieces)

    def _wait_big(self) -> None:
        """Wait for a place among the queries of large pages, as long as the query may run."""
        while not _big.acquire(timeout=0.1):
            self._check()
        self._holds_big = True

    def _bound_retry_after(self, response: requests.Response) -> None:
        """Forget a ``Retry-After`` not worth waiting for: the Trino client then tries again on
        its own pace, a few times, and the call ends with the error."""
        asked = response.headers.get("Retry-After")
        if asked is None:
            return
        left = self._left()
        most = RETRY_AFTER_SECONDS if left is None else left
        if not (asked.isascii() and asked.isdigit()) or int(asked[:9]) > most:
            del response.headers["Retry-After"]


def _readable(body: bytes) -> None:
    """Raise `UnreadableAnswer` for a body that is not a page of Trino's protocol. An empty
    one is the Trino client's to try again."""
    if not body.strip():
        return
    try:
        page = json.loads(body) if len(body) <= _PIECE else None
    except ValueError:
        page = False
    if page is None:
        # A long page is parsed once, by the Trino client: only its ends are looked at here.
        ok = body.lstrip()[:1] == b"{" and body.rstrip()[-1:] == b"}"
    else:
        ok = isinstance(page, dict) and {"id", "stats", "infoUri"} <= page.keys()
    if not ok:
        raise UnreadableAnswer(
            "what answered is not Trino, or its answer was cut: a proxy or a sign-in page may "
            "stand at TRINO_HOST. The statement itself may be right"
        )
