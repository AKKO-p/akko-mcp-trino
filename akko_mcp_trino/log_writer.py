"""One thread writes every log line, so that nothing that serves ever waits for stderr.

stderr is a pipe that the container runtime, or the MCP host over stdio, reads. A reader that
stalls (a node whose disk is full, a collector that hangs, a host that never reads) fills the
pipe, and a write then blocks for as long as it does. Written from the event loop, one line
would stop the whole server. `LineWriter` takes a line in a queue and returns at once; its thread
writes.

The queue is bounded in bytes (``MAX_BYTES``). The technical lines may fill half of it, the rest
is left to the audit's. A line that finds no room is dropped and counted: for the audit, the gap
in ``seq`` says so too. A line whose write fails is kept and tried again every
``RETRY_SECONDS``, from the byte it stopped at, so that a disk full for a minute loses
nothing.

`AuditGuard` is what ``MCP_AUDIT_REQUIRED=true`` adds: no tool call is served while the audit
cannot be written, and no answer leaves before its audit line is written.
"""

from __future__ import annotations

import asyncio
import os
import queue
import threading
import time
from typing import Any, Callable, Optional, TextIO

# The most bytes of lines waiting to be written: about 25 000 lines of the audit.
MAX_BYTES = 8 * 1024 * 1024
# Between two tries of a line whose write failed.
RETRY_SECONDS = 1.0
# A line that waits longer than this says that stderr is stalled.
STALLED_SECONDS = 5.0
# How long an answer waits for its audit line, with MCP_AUDIT_REQUIRED=true.
CONFIRM_SECONDS = 5.0


class LineWriter:
    """The queue of the lines and the thread that writes them to ``stream``."""

    def __init__(
        self,
        stream: TextIO,
        *,
        max_bytes: int = MAX_BYTES,
        retry_seconds: float = RETRY_SECONDS,
        stalled_seconds: float = STALLED_SECONDS,
        on_dropped: Optional[Callable[[], Any]] = None,
        on_failure: Optional[Callable[[], Any]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Start the thread; ``on_dropped`` is called for each audit line dropped,
        ``on_failure`` for each audit line whose first write failed."""
        self._stream = stream
        self._max, self._retry, self._stalled = max_bytes, retry_seconds, stalled_seconds
        self._on_dropped, self._on_failure, self._clock = on_dropped, on_failure, clock
        # A SimpleQueue, whose put is reentrant: a signal handler may log in the middle of one.
        self._queue: queue.SimpleQueue[Any] = queue.SimpleQueue()
        self._lock = threading.RLock()
        self._bytes = 0
        self._busy_since: Optional[float] = None  # when the write under way began
        self._failing = False
        self._dropped = 0  # the audit's lines dropped
        self._closing = threading.Event()
        self._thread = threading.Thread(target=self._run, name="mcp-log-writer", daemon=True)
        self._thread.start()

    @property
    def dropped(self) -> int:
        """The audit lines dropped so far, for want of room."""
        return self._dropped

    def put(self, text: str, *, audit: bool = False) -> bool:
        """Take one line, without its newline, and return at once: False when it was dropped."""
        data = (text + "\n").encode("utf-8", "backslashreplace")
        room = self._max if audit else self._max // 2
        with self._lock:
            kept = self._bytes + len(data) <= room and not self._closing.is_set()
            if kept:
                self._bytes += len(data)
            elif audit:
                self._dropped += 1
        if kept:
            self._queue.put((data, audit))
        elif audit and self._on_dropped is not None:
            self._on_dropped()
        return kept

    def stalled(self) -> bool:
        """Whether lines cannot be written now: the last write failed, or the one under way
        has waited too long."""
        since = self._busy_since
        return self._failing or (since is not None and self._clock() - since > self._stalled)

    def after(self, done: Callable[[], Any]) -> None:
        """Call ``done`` from the writer's thread once every line taken so far is written."""
        self._queue.put(done)

    def close(self, timeout: float = 2.0) -> bool:
        """Write what is left, for ``timeout`` seconds at most, and end the thread; whether
        everything was written. No line is taken afterwards."""
        self._closing.set()
        self._queue.put(None)
        self._thread.join(timeout)
        return not self._thread.is_alive() and not self._bytes

    def _run(self) -> None:
        while (item := self._queue.get()) is not None:
            if callable(item):
                item()
                continue
            data, audit = item
            self._busy_since = self._clock()
            written = self._write(data, audit)
            self._busy_since = None
            with self._lock:
                self._bytes -= len(data) if written else 0

    def _write(self, data: bytes, audit: bool) -> bool:
        """Write ``data`` whole, trying again after a failure from where it stopped; False when
        the writer closed meanwhile."""
        view = memoryview(data)
        while True:
            try:
                while view:
                    view = view[self._emit(view) :]
                self._failing = False
                return True
            except (OSError, ValueError):  # ValueError: the stream is closed
                if audit and not self._failing and self._on_failure is not None:
                    self._on_failure()
                self._failing = True
            if self._closing.wait(self._retry):
                return False

    def _emit(self, view: memoryview) -> int:
        """Write some of ``view``, and how many bytes were written. To the file descriptor
        when there is one: a buffer between the two would hide what a failed write kept."""
        try:
            fd = self._stream.fileno()
        except (AttributeError, OSError, ValueError):
            self._stream.write(bytes(view).decode("utf-8"))
            self._stream.flush()
            return len(view)
        return os.write(fd, view)


class AuditGuard:
    """``MCP_AUDIT_REQUIRED=true``: a tool call is served only when its audit line can be
    written, and answered only once it is."""

    def __init__(self, writer: LineWriter, confirm_seconds: float = CONFIRM_SECONDS) -> None:
        """Watch ``writer``; an answer waits ``confirm_seconds`` at most for its line."""
        self._writer, self._confirm = writer, confirm_seconds

    def blocked(self) -> bool:
        """Whether the audit cannot be written now."""
        return self._writer.stalled()

    def mark(self) -> int:
        """What ``confirmed`` compares with: taken before the call's line is recorded."""
        return self._writer.dropped

    async def confirmed(self, mark: int) -> bool:
        """Wait until the lines recorded so far are written; False when an audit line was
        dropped since ``mark`` or when they are not written in time."""
        loop = asyncio.get_running_loop()
        written = loop.create_future()

        def settle() -> None:
            if not written.done():
                written.set_result(True)

        def done() -> None:
            try:
                loop.call_soon_threadsafe(settle)
            except RuntimeError:
                pass  # the loop closed: nobody waits any more

        self._writer.after(done)
        try:
            await asyncio.wait_for(written, self._confirm)
        except asyncio.TimeoutError:
            return False
        return self._writer.dropped == mark
