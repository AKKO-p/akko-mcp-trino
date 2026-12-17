"""What an error means for an agent: the kind that says what to do about it.

Every error a tool answers is ``{"error": message, "kind": …}``, plus ``identifier``
when Trino names the column, table, schema or catalog it could not resolve. The
message is Trino's, cut past `MAX_ERROR_CHARS` characters; the kind is what an agent can act on:

* a Trino user error keeps a kind of its own (``syntax``, ``column``, ``table``,
  ``schema``, ``catalog``, ``permission``, ``function``, ``type``) or ``other``;
* a right refused by the identity provider or the server (``PermissionError``) is
  ``permission`` too;
* the server's own refusals are ``invalid_argument``, ``read_only`` and ``time_budget``,
  ``busy`` when the server or a tool already runs as many calls as it may, and
  ``rate_limited`` when the caller or its application made more calls than the server's
  rate allows: try again after ``retry_after_seconds``, which both carry (the time until one
  more call passes for a rate limit, `BUSY_RETRY_SECONDS`, a short fixed pause, for ``busy``);
  ``audit_unavailable`` when ``MCP_AUDIT_REQUIRED=true`` and the audit cannot be written;
* an engine that could not answer (internal error, connection lost) is ``unavailable``,
  which says nothing about the statement: it is neither valid nor invalid.

A tool that reads Trino's metadata views answers ``metadata_view_error``: the same
explanation, which names what the access control must allow when it refused them.

Every such error reaches the agent as an MCP tool error (`tool_error`): ``isError: true``,
and the JSON as its text, whether a tool answered it, the server refused the call before its
tool ran, or the call ran out of its budget.

The audit is not affected: it keeps ``akko_mcp_trino.audit.error_code``.
"""

import re
from typing import Any, Mapping, Union

import pydantic_core
from mcp.types import CallToolResult, TextContent
from trino.exceptions import HttpError, OperationalError

INVALID_ARGUMENT = "invalid_argument"
READ_ONLY = "read_only"
TIME_BUDGET = "time_budget"
BUSY = "busy"
RATE_LIMITED = "rate_limited"
# The field of a busy or rate_limited error that says when to call again, in whole seconds.
RETRY_AFTER = "retry_after_seconds"
# The pause a busy error asks for. When a slot frees is not known: it frees as a call in flight
# ends, and most read calls end within a second or two, while the longest may run up to its
# budget. A short fixed pause lets an agent back off without stalling; one derived from the budget
# would make every agent wait far longer than a slot takes to free. Agents should add jitter and
# back off further on a second refusal.
BUSY_RETRY_SECONDS = 2
AUDIT_UNAVAILABLE = "audit_unavailable"
UNAVAILABLE = "unavailable"
OTHER = "other"
PERMISSION = "permission"

# Trino's error names (the error codes of its StandardErrorCode) to what an agent can act
# on. A user error outside this table is "other".
ERROR_KINDS: Mapping[str, str] = {
    "SYNTAX_ERROR": "syntax",
    "COLUMN_NOT_FOUND": "column",
    "MISSING_COLUMN_NAME": "column",
    "AMBIGUOUS_NAME": "column",
    "TABLE_NOT_FOUND": "table",
    "MISSING_TABLE": "table",
    "SCHEMA_NOT_FOUND": "schema",
    "MISSING_SCHEMA_NAME": "schema",
    "CATALOG_NOT_FOUND": "catalog",
    "MISSING_CATALOG_NAME": "catalog",
    "PERMISSION_DENIED": "permission",
    "FUNCTION_NOT_FOUND": "function",
    "TYPE_MISMATCH": "type",
    "INVALID_LITERAL": "type",
}
_NAMED = re.compile(r"\b(column|table|schema|catalog) '([^']+)'", re.I)
# A message longer than this is no explanation: the page of a proxy, or a statement written back.
MAX_ERROR_CHARS = 8000
# The Trino client raises an HTTP error as it is or as an OperationalError, as it reads a row.
_CONNECTION_ERRORS = (OSError, HttpError, OperationalError)
# The kinds of an error on a metadata view that its access control can be the cause of.
VIEW_REFUSED = (PERMISSION, "catalog", "table")
METADATA_VIEWS_HINT = (
    "This tool reads system.jdbc.columns and system.metadata.table_comments, which Trino "
    "filters for each user; the access control must allow reading them."
)


def explain_error(exc: BaseException) -> dict:
    """``{"error", "kind"}`` for ``exc``, plus ``"identifier"`` when Trino names the object
    its kind is about. ``error`` is the exception's message, cut past `MAX_ERROR_CHARS`
    characters, and then says so."""
    message = str(exc)
    if len(message) > MAX_ERROR_CHARS:
        message = message[:MAX_ERROR_CHARS] + "... (message cut)"
    out: dict[str, Any] = {"error": message}
    name = getattr(exc, "error_name", None)
    if isinstance(exc, TimeoutError):  # CallTimeout is one
        out["kind"] = TIME_BUDGET
    elif name and getattr(exc, "error_type", None) == "USER_ERROR":
        kind = ERROR_KINDS.get(str(name), OTHER)
        out["kind"] = kind
        named = _NAMED.search(str(getattr(exc, "message", "") or exc))
        if named and named.group(1).lower() == kind:
            out["identifier"] = named.group(2)
    elif isinstance(exc, PermissionError):  # an OSError, but a refusal, not a lost connection
        out["kind"] = PERMISSION
    elif name or isinstance(exc, _CONNECTION_ERRORS):
        out["kind"] = UNAVAILABLE
    elif isinstance(exc, ValueError):
        out["kind"] = INVALID_ARGUMENT
    else:
        out["kind"] = OTHER
    return out


def metadata_view_error(exc: BaseException) -> dict:
    """``explain_error(exc)`` for a tool that reads Trino's metadata views: a refusal (kind
    ``permission``), or a view Trino does not show (``catalog``, ``table``), says what the
    access control must allow. No other way is tried: the error says why."""
    out = explain_error(exc)
    if out["kind"] in VIEW_REFUSED:
        said = out["error"] if out["error"].endswith(".") else out["error"] + "."
        out["error"] = f"{said} {METADATA_VIEWS_HINT}"
    return out


def tool_error(error: Union[str, Mapping[str, Any]]) -> CallToolResult:
    """The MCP tool error the agent receives for ``error``, the one way the server makes one:
    ``isError: true``, and the error's JSON as its only text, without structured content.
    ``error`` is that JSON, or a mapping a tool returned, written as the SDK writes a tool's
    dict, so that the text stays what it was before the flag was set."""
    if isinstance(error, str):
        text = error
    else:
        text = pydantic_core.to_json(error, fallback=str, indent=2).decode()
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)
