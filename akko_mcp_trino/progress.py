"""The progress of a long tool call: a message every few seconds while it runs.

A tool answers once, at its end. Between the two, a client that asked for it (a
``progressToken`` in the request's ``_meta``) receives ``notifications/progress`` every
``MCP_PROGRESS_SECONDS``: a person sees that the call runs, and a client that extends its
timeout on progress keeps waiting. A client that asked for nothing receives nothing, and a call
shorter than the interval sends none.

``progress`` is the seconds the call has run, which always grows, as the MCP specification
requires; there is no ``total``, since Trino does not say how long a query will last. The message
holds nothing of the statement, of the data or of the caller.

It works from one place, a middleware of the MCP SDK, for every built-in tool and every tool of a
plugin that takes no SDK ``Context``. A tool that takes one may report its own progress, on the
same token: two counts would go backwards, so its progress is left to it. What the middleware
sends never changes the call: a notification that fails ends the reports, not the call, and none
leaves after the answer.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable, Collection, Mapping

# The shortest interval but 0 (off): a report is for a person, and each one is a message.
MIN_PROGRESS_SECONDS = 1.0
DEFAULT_PROGRESS_SECONDS = 5.0
_log = logging.getLogger(__name__)


def asked(ctx: Any) -> bool:
    """Whether the message is a tool call whose client asked for its progress."""
    if getattr(ctx, "method", None) != "tools/call":
        return False
    meta = getattr(ctx, "meta", None)
    if not isinstance(meta, Mapping):
        return False
    # The SDK names it in snake case once it has parsed the request.
    token = meta.get("progress_token", meta.get("progressToken"))
    return isinstance(token, (str, int)) and not isinstance(token, bool)


async def _report(session: Any, every: float) -> None:
    """Send the seconds elapsed every ``every`` seconds, until cancelled."""
    started = time.monotonic()
    try:
        while True:
            await asyncio.sleep(every)
            elapsed = round(time.monotonic() - started, 1)
            await session.report_progress(elapsed, message=f"running for {elapsed:.0f} s")
    except Exception as exc:  # noqa: BLE001 - a report that fails never fails the call
        _log.debug("the progress of a call is no longer reported: %s", type(exc).__name__)


def takes_context(fn: Callable[..., Any]) -> bool:
    """Whether a tool's function receives the SDK's ``Context``, so may report its progress."""
    from mcp.server.mcpserver.utilities.context_injection import find_context_parameter

    return find_context_parameter(fn) is not None


def progress_reports(
    every: float, own: Collection[str] = ()
) -> Callable[[Any, Callable[[Any], Any]], Any]:
    """The SDK middleware that reports the progress of tool calls every ``every`` seconds, but
    of the tools named in ``own``, which report theirs. ``own`` is read at each call: the server
    fills it once its tools are registered."""

    async def report(ctx: Any, call_next: Callable[[Any], Any]) -> Any:
        if not asked(ctx) or (getattr(ctx, "params", None) or {}).get("name") in own:
            return await call_next(ctx)
        reports = asyncio.create_task(_report(ctx.session, every))
        try:
            return await call_next(ctx)
        finally:
            # Ended before the answer leaves: no report may follow it.
            reports.cancel()
            await asyncio.wait({reports})

    return report
