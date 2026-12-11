"""The thread that writes the log lines: nothing that logs waits for stderr, no line is lost
while there is room, and a server told to never serves without its audit."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import threading
import time

import pytest

from akko_mcp_trino import logs
from akko_mcp_trino.audit import AuditEvent, InMemoryAudit, LoggingAudit, RefusalEvent
from akko_mcp_trino.execution import CallGate
from akko_mcp_trino.log_writer import AuditGuard, LineWriter
from akko_mcp_trino.metrics import Metrics
from akko_mcp_trino.tools import audited
from tests.tool_doubles import core_config


def _until(condition, seconds=10.0):
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "condition not reached"
        time.sleep(0.01)


class _Broken(io.StringIO):
    """A stream whose writes fail while ``broken``."""

    broken = True

    def write(self, text):
        if self.broken:
            raise OSError(28, "No space left on device")
        return super().write(text)


def test_lines_are_written_in_order_and_the_close_writes_what_is_left():
    out = io.StringIO()
    writer = LineWriter(out)
    assert all(writer.put(f"line {n}", audit=n % 2 == 0) for n in range(500))
    assert writer.close() is True
    assert out.getvalue().splitlines() == [f"line {n}" for n in range(500)]
    assert writer.put("late", audit=True) is False and writer.dropped == 1


def test_a_pipe_nobody_reads_never_holds_the_caller_and_loses_nothing_once_read():
    read, write = os.pipe()
    now = [0.0]
    with os.fdopen(write, "w") as stream:
        writer = LineWriter(stream, clock=lambda: now[0])
        line = "x" * 999
        started = time.monotonic()
        assert all(writer.put(line, audit=True) for _ in range(1000))
        assert time.monotonic() - started < 2
        _until(lambda: writer._busy_since is not None)
        time.sleep(0.1)
        assert not writer.stalled()
        now[0] = 6.0
        _until(writer.stalled)
        got = b""
        while len(got) < 1000 * 1000:
            got += os.read(read, 65536)
        assert writer.close() and not writer.stalled()
    os.close(read)
    assert got == (line + "\n").encode() * 1000


def test_the_technical_lines_leave_half_of_the_queue_to_the_audit():
    dropped = []
    stream = _Broken()
    writer = LineWriter(
        stream, max_bytes=100, retry_seconds=0.01, on_dropped=lambda: dropped.append(1)
    )
    nine = "x" * 9  # ten bytes with its newline
    assert [writer.put(nine) for _ in range(6)] == [True] * 5 + [False]
    assert dropped == [] and writer.dropped == 0, "a technical line dropped is no audit line"
    assert [writer.put(nine, audit=True) for _ in range(6)] == [True] * 5 + [False]
    assert (len(dropped), writer.dropped) == (1, 1)
    stream.broken = False
    assert writer.close()
    assert stream.getvalue() == (nine + "\n") * 10


def test_an_audit_line_whose_write_fails_is_tried_again_and_counted_once():
    failures = []
    stream = _Broken()
    writer = LineWriter(stream, retry_seconds=0.01, on_failure=lambda: failures.append(1))
    writer.put("first", audit=True)
    _until(writer.stalled)
    time.sleep(0.1)
    assert failures == [1]
    stream.broken = False
    _until(lambda: not writer.stalled())
    assert writer.close()
    assert stream.getvalue() == "first\n"


def test_a_close_while_the_stream_is_broken_ends_and_says_so():
    writer = LineWriter(_Broken(), retry_seconds=60)
    writer.put("a")
    writer.put("b", audit=True)
    _until(writer.stalled)
    started = time.monotonic()
    assert writer.close() is False
    assert time.monotonic() - started < 2


def test_a_short_write_goes_on_from_where_it_stopped(monkeypatch):
    read, write = os.pipe()
    real = os.write
    with os.fdopen(write, "w") as stream:
        monkeypatch.setattr(os, "write", lambda fd, data: real(fd, bytes(data)[:3]))
        writer = LineWriter(stream)
        writer.put("é" * 10 + "\udc80")  # what UTF-8 cannot carry is escaped, never an error
        assert writer.close()
    assert os.read(read, 1000).decode() == "é" * 10 + "\\udc80\n"
    os.close(read)


# ---- the loggers


@pytest.fixture
def restored():
    """The root and audit loggers, and uvicorn's, as they were."""
    names = ("", "mcp.audit", "uvicorn", "uvicorn.access", "uvicorn.error")
    saved = {n: list(logging.getLogger(n).handlers) for n in names}
    levels = {n: (logging.getLogger(n).level, logging.getLogger(n).propagate) for n in names}
    yield
    for name, handlers in saved.items():
        log = logging.getLogger(name)
        log.handlers[:] = handlers
        log.setLevel(levels[name][0])
        log.propagate = levels[name][1]


def test_every_logger_writes_through_the_writer_uvicorn_included(restored, capsys):
    out = io.StringIO()
    writer = LineWriter(out)
    logs.configure_logging("text", logging.INFO, writer=writer)
    logging.config.dictConfig(logs.uvicorn_log_config("text", writer))
    LoggingAudit().record(AuditEvent(request_id="r", tool="t", subject="alice", ok=True))
    logging.getLogger("akko").warning("technical")
    logging.getLogger("uvicorn.error").info("started")
    assert writer.close()
    lines = out.getvalue().splitlines()
    assert lines[0].startswith("INFO:mcp.audit:{") and lines[1] == "WARNING:akko:technical"
    assert lines[2].startswith("INFO:") and lines[2].endswith("started")
    assert capsys.readouterr() == ("", "")
    assert logs.uvicorn_log_config("json", writer) is None


# ---- MCP_AUDIT_REQUIRED


def _guarded(writer, confirm=5.0):
    metrics = Metrics()
    audit = InMemoryAudit()

    class _Written:
        def record(self, event):
            audit.record(event)
            writer.put("line", audit=True)

    gate = CallGate(2, metrics=metrics, guard=AuditGuard(writer, confirm))
    tool = audited(_Written(), lambda: '{"rows": [[42]]}', name="t", gate=gate)
    return tool, audit, metrics


def _refusals(metrics):
    return metrics.registry.get_sample_value(
        "mcp_trino_request_refusals_total", {"reason": "audit_unavailable"}
    )


def test_a_required_audit_that_is_written_changes_no_answer():
    writer = LineWriter(io.StringIO())
    tool, audit, metrics = _guarded(writer)
    assert asyncio.run(tool()) == '{"rows": [[42]]}'
    assert len(audit.events) == 1 and _refusals(metrics) is None
    writer.close()


def test_a_call_is_refused_before_it_runs_while_the_audit_cannot_be_written():
    stream = _Broken()
    writer = LineWriter(stream, retry_seconds=0.01)
    writer.put("stuck", audit=True)
    _until(writer.stalled)
    tool, audit, metrics = _guarded(writer)
    reply = asyncio.run(tool())
    assert reply.is_error
    assert json.loads(reply.content[0].text)["kind"] == "audit_unavailable"
    assert isinstance(audit.events[0], RefusalEvent)
    assert audit.events[0].reason == "audit_unavailable" and _refusals(metrics) == 1
    stream.broken = False
    _until(lambda: not writer.stalled())
    assert asyncio.run(tool()) == '{"rows": [[42]]}', "served again without a restart"
    writer.close()


def test_an_answer_whose_line_is_not_written_in_time_is_withheld():
    stream = _Broken()
    writer = LineWriter(stream, retry_seconds=0.5)
    tool, audit, metrics = _guarded(writer, confirm=0.05)
    reply = asyncio.run(tool())
    assert "42" not in reply.content[0].text and reply.is_error
    assert audit.events[0].ok is True, "the line says the call ran: it did"
    assert _refusals(metrics) == 1
    stream.broken = False
    writer.close()  # the marker of an answer nobody waits for any more ends quietly


def test_an_answer_whose_line_was_dropped_is_withheld():
    writer = LineWriter(io.StringIO(), max_bytes=3)
    tool, _, _ = _guarded(writer)
    assert asyncio.run(tool()).is_error
    writer.close()


def test_a_marker_settled_twice_or_late_is_harmless():
    """The writer may reach a marker as its wait times out."""
    gate = threading.Event()

    class _Held(io.StringIO):
        def write(self, text):
            gate.wait(5)
            return super().write(text)

    writer = LineWriter(_Held())
    guard = AuditGuard(writer, 0.05)

    async def run():
        writer.put("held", audit=True)
        assert await guard.confirmed(guard.mark()) is False
        gate.set()
        await asyncio.sleep(0.1)  # the marker comes now, its wait over

    asyncio.run(run())
    assert writer.close()


# ---- the refusals a minute


def _lines(caplog):
    return [r.audit for r in caplog.records if r.name == "mcp.audit"]


def _refusal(reason="missing_token", subject="", ip="192.0.2.1", tool=""):
    return RefusalEvent(
        request_id="r", reason=reason, status=401, client_ip=ip, subject=subject, tool=tool
    )


def test_a_flood_of_refusals_is_counted_past_its_rate_and_hides_no_other_line(caplog):
    caplog.set_level(logging.INFO, "mcp.audit")
    logging.getLogger("mcp.audit").propagate = True
    now, metrics = [0.0], Metrics()
    metrics.known_tools(["execute_query"])
    audit = LoggingAudit(metrics=metrics, refusals_per_minute=2, clock=lambda: now[0])
    for n in range(50):
        audit.record(_refusal(ip=f"192.0.2.{n % 30}"))
    audit.record(_refusal(ip=""))
    audit.record(_refusal(reason="bad_signature"))
    audit.tick()  # the minute is not over
    assert [x["reason"] for x in _lines(caplog)] == ["missing_token"] * 2 + ["bad_signature"]
    now[0] = 61.0
    audit.tick()
    audit.tick()
    line = _lines(caplog)[-1]
    assert len(_lines(caplog)) == 4 and line["seq"] == 4, "seq has no gap: nothing is lost"
    assert (line["event"], line["reason"], line["repeated"]) == ("refused", "missing_token", 49)
    assert len(line["client_ips"]) == 20 and line["client_ips_cut"] >= 1
    assert line["since"] <= line["ts"] and line["request_id"] == line["client_ip"] == ""


def test_the_count_is_written_by_the_next_refusal_or_by_the_stop(caplog):
    caplog.set_level(logging.INFO, "mcp.audit")
    logging.getLogger("mcp.audit").propagate = True
    now, metrics = [0.0], Metrics()
    metrics.known_tools(["execute_query"])
    audit = LoggingAudit(metrics=metrics, refusals_per_minute=1, clock=lambda: now[0])
    limited = dict(reason="rate_limited", tool="execute_query")
    for subject in ("alice", "alice", "bob"):
        audit.record(_refusal(subject=subject, **limited))
    assert [x["subject"] for x in _lines(caplog)] == ["alice", "bob"], "each caller its own"
    now[0] = 61.0
    audit.record(_refusal(subject="alice", **limited))
    audit.record(_refusal(subject="alice", **limited))
    audit.stop("signal")
    tail = _lines(caplog)[2:]
    assert [x.get("repeated") for x in tail] == [1, None, 1, None]
    assert "tool" not in tail[0] and tail[-1]["last_seq"] == 5
    counted = metrics.registry.get_sample_value(
        "mcp_trino_tool_calls_total", {"tool": "execute_query", "outcome": "refused"}
    )
    assert counted == 5, "the metric counts every refused call, written or not"


def test_refusals_held_without_metrics_are_counted_too():
    audit = LoggingAudit(refusals_per_minute=1)
    audit.record(_refusal())
    audit.record(_refusal())
    audit.stop("signal")
    assert audit.last_seq == 3


def test_a_stop_in_the_middle_of_a_line_neither_hangs_nor_reuses_a_number():
    """Over stdio, SIGTERM writes the server_stop line from a handler that may interrupt the
    very write of another line, in the same thread."""
    seen = []

    class _Interrupted(logging.Handler):
        def emit(self, record):
            seen.append(record.audit["seq"])
            if len(seen) == 1:
                audit.stop("signal")

    log = logging.getLogger("test.interrupted")
    log.addHandler(_Interrupted())
    log.setLevel(logging.INFO)
    audit = LoggingAudit(log)
    thread = threading.Thread(target=audit.record, args=(_refusal(),), daemon=True)
    thread.start()
    thread.join(5)
    assert not thread.is_alive() and seen == [1, 2]


def test_the_settings_of_the_audit_are_read_and_checked(monkeypatch, capsys):
    from akko_mcp_trino.__main__ import check_config

    assert any(
        "MCP_AUDIT_REFUSALS_PER_MINUTE" in p
        for p in core_config(audit_refusals_per_minute=-1).problems()
    )
    check_config(core_config(audit_refusals_per_minute=0, audit_required=True))
    out = capsys.readouterr().out
    assert "refusals audited, each of them; no call served unless its line is written" in out
