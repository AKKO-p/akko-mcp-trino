"""What each query of a tool call tells Trino of the call (since 0.10.0).

Trino keeps what a client sends with a query: in its query history (``system.runtime.queries``,
``/v1/query``), in what its event listeners write, and, for the text of the statement, in the
audit of its access control. Each query of a call carries, by default:

* ``X-Trino-Trace-Token``: the call's ``request_id`` (``TRINO_TRACE_TOKEN=request_id|off``);
* ``X-Trino-Client-Info``: a compact JSON of the call, at most ``CLIENT_INFO_MAX_BYTES``
  (``TRINO_CLIENT_INFO=on|off``): ``app``, ``v``, ``request_id``, ``tool``, ``mcp_client``,
  ``client_id``, ``trace_id``, and ``subject`` in ``service`` mode only, where Trino does not
  see the person (in ``jwt`` and ``impersonation`` Trino's user is the person); empty fields
  are left out;
* the client tags ``request_id=<id>`` and ``tool=<tool>`` (``TRINO_CLIENT_TAGS=on|off``),
  which the ``trino-tags`` module used to add.

``TRINO_SQL_COMMENT=on`` also puts ``/* akko-mcp-trino request_id='<id>' tool='<tool>' */``
before the statement: the only carrier that reaches an audit that keeps the statement and
nothing else. Off by default. The comment is built by the server after the statement was
checked, from values restricted to letters, digits, ``.``, ``_``, ``:`` and ``-``: nothing in
it can close it. The audit line's ``sql_sha256`` is then the digest of the text sent.

Never sent: a ``traceparent`` of the client (it would let a client decide what Trino traces),
its ``tracestate`` or ``baggage``, the token, the SQL in a header.
"""

from __future__ import annotations

import json
import re
from typing import Any, Optional

from . import __version__
from .audit import ToolCall, current_call, current_mcp_client, current_request_id, current_trace
from .config import Config
from .identity import current_principal

APP = "akko-mcp-trino"
TRACE_TOKEN_HEADER = "X-Trino-Trace-Token"
CLIENT_INFO_HEADER = "X-Trino-Client-Info"
CLIENT_INFO_MAX_BYTES = 1024
# A value a tag, the trace token or the comment carries as it is.
_TOKEN = re.compile(r"[A-Za-z0-9._:-]{1,128}")
# The longest declared value the client info keeps (client_id, subject).
_DECLARED_CHARS = 128
# Past CLIENT_INFO_MAX_BYTES, the fields the client info drops, in this order: what the client
# declared first, never ``app``, ``request_id`` nor ``subject``, which name the call and, in
# ``service`` mode, the only trace of the caller in Trino's history. Those three, each bounded
# (128 printable characters, at most doubled by JSON's escapes), always fit.
_DROP_FIRST = ("mcp_client", "trace_id", "client_id", "tool", "v")


def _token(value: Any) -> str:
    """``value`` when it is a plain token, else empty."""
    return value if isinstance(value, str) and _TOKEN.fullmatch(value) else ""


def _printable(value: Any) -> str:
    """``value`` as printable ASCII (``?`` for anything else), at most ``_DECLARED_CHARS``."""
    if not isinstance(value, str):
        return ""
    return "".join(ch if 32 <= ord(ch) < 127 else "?" for ch in value[:_DECLARED_CHARS])


def tool_label(call: Optional[ToolCall]) -> str:
    """The tool of ``call`` as Trino receives it: its name when a plain token, else
    ``other``; empty outside a call."""
    if call is None:
        return ""
    return _token(call.tool) or "other"


def call_tags(config: Config) -> list[str]:
    """The client tags of a query run now: ``request_id=`` and ``tool=``, each when known;
    none with ``TRINO_CLIENT_TAGS=off``."""
    if config.trino_client_tags != "on":
        return []
    tags = []
    request_id = _token(current_request_id())
    if request_id:
        tags.append(f"request_id={request_id}")
    tool = tool_label(current_call())
    if tool:
        tags.append(f"tool={tool}")
    return tags


def client_info(config: Config) -> str:
    """The ``X-Trino-Client-Info`` of a query run now: compact JSON, empty fields left out,
    at most ``CLIENT_INFO_MAX_BYTES`` (past it, fields dropped in the order of `_DROP_FIRST`,
    so that ``request_id`` and ``subject`` stay)."""
    principal = current_principal()
    trace_id, _, _ = current_trace()
    fields = {
        "app": APP,
        "v": __version__,
        "request_id": _token(current_request_id()),
        "tool": tool_label(current_call()),
        "mcp_client": current_mcp_client(),
        "client_id": _printable(getattr(principal, "client_id", "")),
        "trace_id": trace_id,
        "subject": (
            _printable(getattr(principal, "subject", ""))
            if config.trino_identity_mode == "service"
            else ""
        ),
    }
    kept = {name: value for name, value in fields.items() if value}
    text = json.dumps(kept, separators=(",", ":"))
    for name in _DROP_FIRST:
        if len(text) <= CLIENT_INFO_MAX_BYTES:
            break
        kept.pop(name, None)
        text = json.dumps(kept, separators=(",", ":"))
    return text


def call_headers(config: Config) -> dict[str, str]:
    """The headers a query run now sends besides the Trino client's own."""
    headers = {}
    if config.trino_trace_token == "request_id":
        request_id = _token(current_request_id())
        if request_id:
            headers[TRACE_TOKEN_HEADER] = request_id
    if config.trino_client_info == "on":
        headers[CLIENT_INFO_HEADER] = client_info(config)
    return headers


def commented(config: Config, sql: str) -> str:
    """``sql`` as sent: with ``TRINO_SQL_COMMENT=on`` and within a call, after a comment
    that names the call's request id and tool; else as it is."""
    call = current_call()
    if config.trino_sql_comment != "on" or call is None:
        return sql
    parts = [APP]
    request_id = _token(current_request_id())
    if request_id:
        parts.append(f"request_id='{request_id}'")
    parts.append(f"tool='{tool_label(call)}'")
    return f"/* {' '.join(parts)} */ {sql}"
