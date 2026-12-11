"""The log output breaks under a real server: nobody reads stderr, or it is closed.

A container runtime that stalls, a node whose disk is full, a host over stdio that never reads
stderr: the pipe fills, and a server that wrote to it from its event loop would stop answering
while /health, on its own port, still said ok.
"""

from __future__ import annotations

import json
import signal
import threading
import time
import urllib.error
import urllib.request

import pytest

from akko_mcp_trino.app import build_asgi_app
from akko_mcp_trino.health import LoopWatch, build_health_app
from tests.test_instances import _end, _rpc, _server, trino  # noqa: F401 - a fixture

_CALL = {"name": "execute_query", "arguments": {"sql": "SELECT 42"}}
_FLOOD = 600  # more lines than a pipe holds


def _kind(answer):
    return json.loads(answer["result"]["content"][0]["text"]).get("kind")


def _health(proc, path):
    port = proc.health_port
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=10) as res:
            return res.status, res.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def _started(trino, **settings):  # noqa: F811
    return _server(trino.port, **settings)


def _drain(proc):
    lines: list[bytes] = []
    thread = threading.Thread(target=lambda: lines.extend(proc.stderr), daemon=True)
    thread.start()
    return lines, thread


@pytest.mark.parametrize("log_format", ["json", "text"])
def test_a_server_whose_stderr_nobody_reads_still_serves_and_loses_no_line(trino, log_format):  # noqa: F811
    proc, port = _started(trino, MCP_LOG_FORMAT=log_format, MCP_RATE_LIMIT_CALLER_PER_MINUTE="0")
    try:
        for rid in range(_FLOOD):
            status, _, answer = _rpc(port, "tools/call", _CALL, rid=rid)
            assert status == 200 and "42" in answer["result"]["content"][0]["text"]
        assert _health(proc, "/health")[0] == 200
        lines, reader = _drain(proc)
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(30) == -signal.SIGTERM
        reader.join(10)
    finally:
        proc.kill()
    text = b"".join(lines).decode()
    audit = [json.loads(x[x.index("{") :]) for x in text.splitlines() if '"event":' in x]
    assert [x["seq"] for x in audit] == list(range(_FLOOD + 2))
    assert (audit[-1]["event"], audit[-1]["calls"]) == ("server_stop", _FLOOD)


def test_a_required_audit_that_nobody_reads_stops_the_calls_then_serves_again(trino):  # noqa: F811
    proc, port = _started(
        trino,
        MCP_LOG_FORMAT="json",
        MCP_AUDIT_REQUIRED="true",
        MCP_RATE_LIMIT_CALLER_PER_MINUTE="0",
    )
    try:
        for rid in range(_FLOOD):
            _, _, answer = _rpc(port, "tools/call", _CALL, rid=rid)
            if _kind(answer) is not None:
                break
        assert _kind(answer) == "audit_unavailable" and answer["result"]["isError"] is True
        ran = len(trino.started)
        time.sleep(1.5)
        assert _kind(_rpc(port, "tools/call", _CALL)[2]) == "audit_unavailable"
        assert len(trino.started) == ran, "Trino receives nothing while the audit is stuck"
        assert _health(proc, "/health")[0] == 200, "a restart would not read the logs either"
        assert _health(proc, "/ready") == (
            503,
            '{"status":"error","reason":"audit_unavailable"}',
        )
        assert "mcp_trino_audit_stalled 1.0" in _health(proc, "/metrics")[1]
        _drain(proc)
        time.sleep(1)
        assert _kind(_rpc(port, "tools/call", _CALL)[2]) is None
        assert _health(proc, "/ready")[0] == 200
    finally:
        proc.terminate()
        proc.wait(30)


def test_a_server_whose_stderr_is_closed_serves_unless_the_audit_is_required(trino):  # noqa: F811
    for required, kind in (("false", None), ("true", "audit_unavailable")):
        proc, port = _started(trino, MCP_AUDIT_REQUIRED=required)
        try:
            proc.stderr.close()
            _rpc(port, "tools/call", _CALL)
            assert _kind(_rpc(port, "tools/call", _CALL, rid=2)[2]) == kind
            assert "mcp_trino_audit_write_failures_total 1.0" in _health(proc, "/metrics")[1]
        finally:
            proc.terminate()
            proc.wait(30)


# ---- /health watches the loop that serves the tools


def test_health_fails_once_the_loop_of_the_tools_stops_beating():
    from starlette.testclient import TestClient

    now = [0.0]
    watch = LoopWatch(30, clock=lambda: now[0])
    client = TestClient(build_health_app(object(), watch=watch))
    assert client.get("/health").status_code == 200, "a server that starts is alive"
    watch.beat()
    now[0] = 30.0
    assert client.get("/health").status_code == 200
    now[0] = 31.0
    answer = client.get("/health")
    assert (answer.status_code, answer.json()["reason"]) == (503, "stalled")
    watch.beat()
    assert client.get("/health").status_code == 200
    now[0] = 99.0
    watch.end()
    assert client.get("/health").status_code == 200, "a server that stops is not stalled"


def test_ready_says_that_a_required_audit_cannot_be_written(caplog):
    from starlette.testclient import TestClient

    blocked = [True]

    class _Trino:
        def ping(self, timeout):
            pass

    client = TestClient(build_health_app(_Trino(), audit_blocked=lambda: blocked[0]))
    assert client.get("/ready").json() == {"status": "error", "reason": "audit_unavailable"}
    assert "the audit cannot be written" in caplog.text
    blocked[0] = False
    assert client.get("/ready").status_code == 200


def test_the_app_beats_while_it_lives(monkeypatch):
    from starlette.applications import Starlette
    from starlette.testclient import TestClient

    from tests.tool_doubles import core_config

    class _Mcp:
        def streamable_http_app(self, **_):
            return Starlette()

    monkeypatch.setattr("akko_mcp_trino.app.PULSE_SECONDS", 0.01)
    beats = []
    app = build_asgi_app(core_config(), _Mcp(), auth_provider=None, pulse=lambda: beats.append(1))
    with TestClient(app):
        time.sleep(0.2)
    seen = len(beats)
    assert seen >= 3
    time.sleep(0.05)
    assert len(beats) == seen


def test_the_pulse_ends_with_the_server(trino):  # noqa: F811
    """No task is left behind to complain at the stop."""
    proc, _ = _started(trino)
    proc.terminate()
    assert "Traceback" not in _end(proc) and proc.returncode == -signal.SIGTERM
