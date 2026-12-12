"""The server's log lines: Python's text format, or one JSON object a line (``MCP_LOG_FORMAT``).

``text``, the default in 0.8, keeps the lines of earlier versions: ``LEVEL:logger:message``,
the audit's JSON as the message of ``mcp.audit``. ``json`` writes every line, the audit's
and the technical ones, as one JSON object with nothing before it: ``ts`` (UTC, ISO 8601
with milliseconds), ``level``, ``logger``, then ``msg`` for a technical line, or the fields of
the audit line at the top level (its own ``ts`` kept), and ``exc`` when an exception goes
with a technical line. Every line goes to stderr: over stdio, stdout is the protocol channel.

The technical lines follow ``MCP_LOG_LEVEL``; the MCP SDK's loggers follow ``MCP_SDK_LOG_LEVEL``
(``WARNING`` by default: at ``INFO`` they write session ids, at ``DEBUG`` the requests). The
audit (``mcp.audit``) has a handler of its own, at ``INFO``, and does not go through the root
logger: no level ever drops one of its lines, and a line it fails to write is counted. The
libraries that write request URLs or bodies (`QUIET_LIBRARIES`) never go below ``WARNING``.

The server writes through one thread (`akko_mcp_trino.log_writer`): a stderr that nobody reads
delays the lines, never the calls.
"""

from __future__ import annotations

import copy
import json
import logging
import sys
from typing import Any, Callable, Optional, TextIO

import uvicorn

from .audit import utc_iso
from .log_writer import LineWriter

TEXT_FORMAT = "%(levelname)s:%(name)s:%(message)s"
AUDIT_LOGGER = "mcp.audit"
SDK_LOGGER = "mcp"
# Loggers whose DEBUG and INFO lines carry what the server never writes: request URLs, and at
# DEBUG the bodies of requests (statements, tokens).
QUIET_LIBRARIES = (
    "httpx",
    "httpcore",
    "httpx2",  # the MCP SDK's HTTP client
    "httpcore2",
    "urllib3",
    "trino",
    "sse_starlette",  # at DEBUG, every chunk it sends
)


class JsonFormatter(logging.Formatter):
    """One JSON object a record, on one line, with nothing before it."""

    def format(self, record: logging.LogRecord) -> str:
        """The record as a JSON line: ``ts``, ``level``, ``logger``, then the audit's fields
        when the record carries them (``LoggingAudit``), else ``msg``."""
        line: dict[str, Any] = {
            "ts": utc_iso(record.created),
            "level": record.levelname,
            "logger": record.name,
        }
        audit = getattr(record, "audit", None)
        if isinstance(audit, dict):
            line.update(audit)
        else:
            line["msg"] = record.getMessage()
        if record.exc_info:
            line["exc"] = self.formatException(record.exc_info)
        return json.dumps(line, separators=(",", ":"), default=str)


class AuditHandler(logging.StreamHandler):
    """The audit's own handler: a line it fails to write calls ``on_failure`` (the metric of
    write failures), then is reported as Python reports any handler's failure."""

    def __init__(self, stream: TextIO, on_failure: Optional[Callable[[], Any]] = None) -> None:
        """Write to ``stream``; call ``on_failure`` for each line not written."""
        super().__init__(stream)
        self._on_failure = on_failure

    def handleError(self, record: logging.LogRecord) -> None:  # noqa: N802 - logging's name
        """Count the line not written, then let logging report it."""
        if self._on_failure is not None:
            self._on_failure()
        super().handleError(record)


class QueuedHandler(logging.Handler):
    """Hands each formatted line to the `LineWriter`: logging never waits for stderr."""

    def __init__(self, writer: LineWriter, *, audit: bool = False) -> None:
        """Write through ``writer``, as a line of the audit when ``audit``."""
        super().__init__()
        self._writer, self._audit = writer, audit

    def emit(self, record: logging.LogRecord) -> None:
        """Queue the record's line; one the writer drops is counted there."""
        self._writer.put(self.format(record), audit=self._audit)


def uvicorn_log_config(log_format: str, writer: LineWriter) -> Optional[dict[str, Any]]:
    """uvicorn's logging: in JSON its lines go through the root logger (None: uvicorn changes
    nothing); in text they keep uvicorn's format, written by ``writer`` like every other."""
    if log_format == "json":
        return None
    config = copy.deepcopy(uvicorn.config.LOGGING_CONFIG)
    for handler in config["handlers"].values():
        formatter = handler["formatter"]
        handler.clear()
        handler.update({"()": lambda: QueuedHandler(writer), "formatter": formatter})
    return config


def configure_logging(
    log_format: str,
    level: int = logging.INFO,
    *,
    sdk_level: int = logging.WARNING,
    on_audit_failure: Optional[Callable[[], Any]] = None,
    stream: Optional[TextIO] = None,
    writer: Optional[LineWriter] = None,
) -> None:
    """Send every log line to stderr (or ``stream``) in ``log_format`` (``text`` or ``json``):
    the technical lines at ``level``, the MCP SDK's at ``sdk_level``, the audit's always,
    through a handler of its own that calls ``on_audit_failure`` for a line it fails to write.
    With ``writer``, every line goes through it instead, and no logger ever waits for stderr: it
    then counts the audit's lines it fails to write. Replaces the handlers the root and audit
    loggers had."""
    out = stream if stream is not None else sys.stderr
    formatter = JsonFormatter() if log_format == "json" else logging.Formatter(TEXT_FORMAT)
    handler = QueuedHandler(writer) if writer is not None else logging.StreamHandler(out)
    handler.setFormatter(formatter)
    root = logging.getLogger()
    for old in list(root.handlers):
        root.removeHandler(old)
    root.addHandler(handler)
    root.setLevel(level)

    audit = logging.getLogger(AUDIT_LOGGER)
    for old in list(audit.handlers):
        audit.removeHandler(old)
    audit_handler: logging.Handler
    if writer is not None:
        audit_handler = QueuedHandler(writer, audit=True)
    else:
        audit_handler = AuditHandler(out, on_audit_failure)
    audit_handler.setFormatter(formatter)
    audit.addHandler(audit_handler)
    audit.setLevel(logging.INFO)
    audit.propagate = False

    logging.getLogger(SDK_LOGGER).setLevel(sdk_level)
    for name in QUIET_LIBRARIES:
        logging.getLogger(name).setLevel(max(logging.WARNING, level))
