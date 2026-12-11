"""A stop that waits for nobody at rest, and one that waits for nobody at all.

Real server processes, real signals, a real (small) Trino. The shutdown timeout is left at its
default, 120 s, and every wait below is far shorter: a server that waits for it fails the test.
The pieces are then taken one by one, in this process.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request

import anyio
import pytest
import uvicorn
from starlette.responses import StreamingResponse

from akko_mcp_trino.http_limits import RequestBody
from akko_mcp_trino.shutdown import (
    CloseConnections,
    Drain,
    Handling,
    StdioStop,
    _Server,
    reserve_port,
)
from tests.test_instances import (
    _INITIALIZE,
    _LEGACY,
    _LONG,
    _ROOT,
    FakeTrino,
    _call_in_thread,
    _end,
    _free_port,
    _rpc,
    _server,
    _until,
)
from tests.test_shutdown import _lifecycle, _stdio_server

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")


class DeafTrino(FakeTrino):
    """A Trino that takes a statement, then answers neither its reads nor its cancel."""

    def __init__(self) -> None:
        super().__init__()
        self.gone = threading.Event()

    def poll(self, qid, port):
        if "lineitem" in self._queries[qid]["sql"]:
            self.gone.wait(60)
        return super().poll(qid, port)

    def cancel(self, qid):
        self.gone.wait(60)
        super().cancel(qid)

    def close(self) -> None:
        self.gone.set()
        super().close()


@pytest.fixture(params=[FakeTrino])
def trino(request):
    fake = request.param()
    yield fake
    fake.close()


class Stream:
    """A ``GET`` kept open by a client that reads it: ``text`` so far, ``closed`` at its end."""

    def __init__(self, port: int, path: str, sent: bytes = b"", **headers: str) -> None:
        self._socket = socket.create_connection(("127.0.0.1", port))
        headers = {"Host": "x", "Accept": "text/event-stream", **headers}
        lines = "".join(f"{name}: {value}\r\n" for name, value in headers.items())
        self._socket.sendall(sent or f"GET {path} HTTP/1.1\r\n{lines}\r\n".encode())
        self.text, self.closed = "", False
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        while data := self._socket.recv(65536):
            self.text += data.decode()
        self.closed = True


_JSON = {"MCP_LOG_FORMAT": "json"}


def _stopped_within(proc: subprocess.Popen, sig: int, seconds: float) -> tuple[int, str]:
    """Send ``sig``; the exit code and the log, the process having ended within ``seconds``."""
    started = time.monotonic()
    proc.send_signal(sig)
    err = _end(proc, seconds + 10)
    assert time.monotonic() - started < seconds, err
    stops = [line["reason"] for line in _lifecycle(err) if line["event"] == "server_stop"]
    assert stops == ["signal"], err
    return proc.returncode, err


# A client at rest.


def test_an_event_stream_at_rest_does_not_hold_the_stop(trino):
    proc, port = _server(trino.port, MCP_STATELESS_HTTP="false", **_JSON)
    session = _rpc(port, "initialize", _INITIALIZE)[1]["mcp-session-id"]
    stream = Stream(port, "/mcp", **{"Mcp-Session-Id": session, "MCP-Protocol-Version": _LEGACY})
    _until(lambda: "200 OK" in stream.text)
    code, err = _stopped_within(proc, signal.SIGTERM, 10)
    assert code == -signal.SIGTERM
    _until(lambda: stream.closed, seconds=5)
    assert stream.text.endswith("0\r\n\r\n"), "the stream ends, it is not cut"
    assert '"level":"ERROR"' not in err, err


def test_a_body_never_finished_does_not_hold_the_stop(trino):
    proc, port = _server(trino.port, **_JSON)
    begun = b"POST /mcp HTTP/1.1\r\nHost: x\r\nContent-Length: 10\r\n\r\n123"
    half = Stream(port, "", begun)
    time.sleep(0.5)
    _, err = _stopped_within(proc, signal.SIGTERM, 10)
    _until(lambda: half.closed, seconds=5)
    assert half.text.startswith("HTTP/1.1 503 ") and "the server is stopping" in half.text
    assert '"level":"ERROR"' not in err, err


def test_over_sse_a_call_in_flight_is_answered_then_the_streams_at_rest_end(trino):
    """The answer of a call leaves on the event stream of its client: the stop ends the streams
    once no call runs, not before."""
    trino.hold = 2.0
    proc, port = _server(trino.port, MCP_TRANSPORT="sse", **_JSON)
    rest, mine = Stream(port, "/sse"), Stream(port, "/sse")
    _until(lambda: "session_id=" in mine.text and "session_id=" in rest.text)
    path = re.search(r"data: (\S+)", mine.text).group(1)

    def post(body: dict) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("POST", path, json.dumps(body), {"Content-Type": "application/json"})
        assert conn.getresponse().status == 202
        conn.close()

    post({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": _INITIALIZE})
    _until(lambda: '"id":0' in mine.text)
    post({"jsonrpc": "2.0", "method": "notifications/initialized"})
    params = {"name": "execute_query", "arguments": {"sql": _LONG}}
    post({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})
    _until(lambda: trino.started)
    _, err = _stopped_within(proc, signal.SIGTERM, 12)
    _until(lambda: mine.closed and rest.closed, seconds=5)
    assert '"id":1' in mine.text and "42" in mine.text, mine.text
    assert trino.cancelled == [] and '"level":"ERROR"' not in err, err


# A stop at once.


@pytest.mark.parametrize("signals", [[signal.SIGTERM, signal.SIGTERM], [signal.SIGINT]])
def test_a_second_sigterm_or_ctrl_c_cancels_the_calls_and_stops(trino, signals):
    proc, port = _server(trino.port, MCP_SHUTDOWN_DELAY_SECONDS="60", **_JSON)
    thread, out = _call_in_thread(port, _LONG)
    _until(lambda: trino.started)
    for sig in signals[:-1]:
        proc.send_signal(sig)
        time.sleep(0.3)
    code, err = _stopped_within(proc, signals[-1], 8)
    assert code == (0 if signals[-1] == signal.SIGINT else -signal.SIGTERM), err
    assert set(trino.cancelled) == set(trino.started), err
    thread.join(10)
    status, _, answer = out[0]
    reply = json.loads(answer["result"]["content"][0]["text"])
    assert status == 200 and "cancel" in reply["error"], "the caller is told why its call ended"


@pytest.mark.parametrize("trino", [DeafTrino], indirect=True)
def test_a_stop_at_once_waits_for_no_trino(trino):
    """Ctrl+C twice, as a person does, on a call whose thread is stuck in Trino."""
    proc, port = _server(trino.port, TRINO_CANCEL_TIMEOUT_SECONDS="30", **_JSON)
    params = {"name": "execute_query", "arguments": {"sql": _LONG}}
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    body = json.dumps(call).encode()
    head = (
        "POST /mcp HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
        f"Accept: application/json, text/event-stream\r\nContent-Length: {len(body)}\r\n\r\n"
    )
    Stream(port, "", head.encode() + body)
    _until(lambda: trino.started)
    time.sleep(0.5)
    proc.send_signal(signal.SIGINT)
    time.sleep(0.5)
    code, err = _stopped_within(proc, signal.SIGINT, 9)
    assert code == 128 + signal.SIGINT, err


# Over stdio.


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_a_signal_over_stdio_cancels_the_call_and_ends_the_process(trino, sig):
    """Its stdin stays open throughout, as under a host that only sends the signal."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MCP_", "TRINO_", "OIDC_"))} | {
        "PYTHONPATH": _ROOT,
        "MCP_TRANSPORT": "stdio",
        "MCP_AUTH_ENABLED": "false",
        "MCP_AUTH_REQUIRED": "false",
        "MCP_LOG_FORMAT": "json",
        "TRINO_HOST": "127.0.0.1",
        "TRINO_PORT": str(trino.port),
        "TRINO_HTTP_SCHEME": "http",
        "TRINO_IDENTITY_MODE": "service",
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "akko_mcp_trino"],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    params = {"name": "execute_query", "arguments": {"sql": _LONG}}
    for message in (
        {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": _INITIALIZE},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
    ):
        proc.stdin.write(json.dumps(message).encode() + b"\n")
        proc.stdin.flush()
    try:
        _until(lambda: trino.started)
        proc.send_signal(sig)
        code = proc.wait(8)
    finally:
        proc.kill()
    err = proc.stderr.read().decode()
    proc.stdin.close()
    assert code == -sig, err
    assert trino.cancelled == trino.started, err
    events = [json.loads(line).get("event") for line in err.splitlines()]
    audited = [event for event in events if event]
    assert audited == ["server_start", "tool_call", "server_stop"], err
    assert _lifecycle(err)[1]["reason"] == "signal"


def test_ctrl_c_over_stdio_at_rest_closes_the_context_and_exits_0(tmp_path):
    proc = _stdio_server(tmp_path)
    proc.send_signal(signal.SIGINT)
    try:
        assert proc.wait(8) == 0
    finally:
        proc.kill()
    assert (tmp_path / "closed").read_text().splitlines() == ["closing", "closed"]
    proc.communicate()


# The health port, and the connections that say nothing.


def test_a_health_port_already_taken_refuses_the_start(trino):
    taken = reserve_port(0)
    port = taken.getsockname()[1]
    try:
        with pytest.raises(OSError):
            reserve_port(port)
        env = {
            **{k: v for k, v in os.environ.items() if not k.startswith(("MCP_", "TRINO_"))},
            "PYTHONPATH": _ROOT,
            "MCP_PORT": str(_free_port()),
            "MCP_HEALTH_PORT": str(port),
            "MCP_AUTH_ENABLED": "false",
            "MCP_AUTH_REQUIRED": "false",
            "MCP_LOG_FORMAT": "json",
            "TRINO_IDENTITY_MODE": "service",
        }
        done = subprocess.run(
            [sys.executable, "-m", "akko_mcp_trino"],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
    finally:
        taken.close()
    assert done.returncode == 3, done.stderr
    assert "the health port cannot be opened, so the server does not start" in done.stderr
    assert f"MCP_HEALTH_PORT={port}: Address already in use" in done.stderr
    assert [line.get("reason") for line in _lifecycle(done.stderr)] == [None, "error"]


def test_silent_connections_are_closed_on_both_ports_and_counted(trino):
    trino.hold = 2.5
    proc, port = _server(trino.port, MCP_REQUEST_HEADER_SECONDS="1")
    try:
        thread, out = _call_in_thread(port, _LONG)  # longer than the bound, and served
        silent = [Stream(p, "", b"GET / HTTP/1.1\r\n") for p in (port, proc.health_port)]
        _until(lambda: all(s.closed for s in silent), seconds=10)
        thread.join(20)
        assert out[0][0] == 200 and "42" in json.dumps(out[0][2])
        url = f"http://127.0.0.1:{proc.health_port}/metrics"
        with urllib.request.urlopen(url, timeout=5) as answer:
            text = answer.read().decode()
        assert 'mcp_trino_request_refusals_total{reason="request_header_timeout"} 2.0' in text
    finally:
        proc.terminate()
        _end(proc)


# The pieces, in this process.


@pytest.fixture(autouse=True)
def _event_streams_untouched(monkeypatch):
    """See the fixture of the same name in ``test_instances``."""
    from sse_starlette.sse import AppStatus

    monkeypatch.setattr(AppStatus, "should_exit", False)
    monkeypatch.setattr(AppStatus, "enable_automatic_graceful_drain", True)


async def _exchange(app, method="GET", messages=(), before=False):
    """Serve one request by ``app``, whose client sends ``messages`` and then stays at rest;
    the drain finishes a moment later, or ``before`` the request. What the client received."""
    drain, sent, waiting = Drain(), [], list(messages)

    async def receive():
        if waiting:
            return waiting.pop(0)
        await anyio.sleep_forever()

    async def send(message):
        sent.append(message)

    if before:
        drain.finish()
    asyncio.get_running_loop().call_later(0.1, drain.finish)
    scope = {"type": "http", "method": method, "path": "/mcp", "headers": []}
    with anyio.fail_after(5):
        await CloseConnections(app, drain)(scope, receive, send)
    return sent


_WHOLE = {"type": "http.request", "body": b"", "more_body": False}
_PART = {"type": "http.request", "body": b"1", "more_body": True}


def test_the_end_of_the_drain_ends_a_stream_and_nothing_more_is_sent_on_it():
    async def forever(scope, receive, send):
        async def chunks():
            yield b"a"
            await anyio.sleep_forever()

        await StreamingResponse(chunks())(scope, receive, send)
        await send({"type": "http.response.start", "status": 200})  # the sse transport does it

    start, first, last = asyncio.run(_exchange(forever, messages=[_WHOLE]))
    assert (start["status"], first["body"]) == (200, b"a")
    assert last == {"type": "http.response.body", "body": b"", "more_body": False}


@pytest.mark.parametrize("before", [False, True])
def test_a_request_without_its_whole_body_is_answered_503_at_the_end_of_the_drain(before):
    async def raises(scope, receive, send):
        while (await receive())["type"] != "http.disconnect":
            pass
        raise RuntimeError("the client left")

    async def never(scope, receive, send):
        raise AssertionError("a call that did not arrive whole")

    body = RequestBody(never, paths=["/mcp"], max_bytes=10, seconds=0)
    for app in (raises, body):
        start, text = asyncio.run(_exchange(app, "POST", [_PART], before))
        assert (start["status"], text["body"]) == (503, b"the server is stopping")


def test_the_end_of_the_drain_leaves_a_call_to_its_answer():
    """The whole request arrived: its wait for the client to leave is not interrupted, and what
    it raises is raised."""

    async def call(scope, receive, send):
        await receive()
        left = asyncio.ensure_future(receive())
        await asyncio.sleep(0.3)
        assert not left.done(), "nobody said that the client left"
        left.cancel()
        await send({"type": "http.response.start", "status": 200})
        await send({"type": "http.response.body", "body": b"42"})

    async def fails(scope, receive, send):
        raise RuntimeError("a defect")

    sent = asyncio.run(_exchange(call, "POST", [_WHOLE]))
    assert [m.get("status", m.get("body")) for m in sent] == [200, b"42"]
    with pytest.raises(RuntimeError, match="a defect"):
        asyncio.run(_exchange(fails))


def _server_object(force=None, handling=None, delay=30.0):
    async def app(scope, receive, send):
        """Nothing is served."""

    config = uvicorn.Config(app, host="127.0.0.1", port=0, lifespan="off", log_config=None)
    return _Server(config, Drain(), delay, force, handling)


def test_a_stop_at_once_is_forced_once_and_uvicorn_is_never_told_to_skip_the_shutdown():
    forced = []
    server = _server_object(forced.append)
    for _ in range(3):
        server.handle_exit(signal.SIGINT, None)
    _until(lambda: forced, seconds=5)
    assert forced == [signal.SIGINT]
    assert server.should_exit and not server.force_exit


def test_the_streams_of_sse_end_once_no_message_was_handled_for_a_moment():
    handling = Handling()
    server = _server_object(handling=handling)
    ended = []

    async def message(_ctx):
        await asyncio.sleep(0.4)
        ended.append(time.monotonic())
        raise ValueError("counted down all the same")

    async def go():
        async def call():
            with pytest.raises(ValueError):
                await handling(None, message)

        running = asyncio.create_task(call())
        await asyncio.sleep(0)
        assert handling.count == 1
        await server._end_idle()
        assert time.monotonic() - ended[0] >= 0.4
        await running

    asyncio.run(go())
    assert handling.count == 0 and server._drain._finished


def test_a_message_under_way_is_waited_for_until_a_deadline():
    handling = Handling()
    handling.count = 1
    started = time.monotonic()
    handling.settle(started + 0.1)
    assert 0.1 <= time.monotonic() - started < 2
    handling.count = 0
    handling.settle(started + 60)
    assert time.monotonic() - started < 2


def test_the_shutdown_of_the_server_ends_what_carries_no_call():
    server = _server_object()

    async def go():
        server.should_exit = True
        await server._serve()
        await server.shutdown()

    asyncio.run(go())
    assert server._drain._finished


def test_a_signal_over_stdio_stops_once_then_ends_the_process(monkeypatch):
    """The stop runs in a thread; a second signal starts no other one; the last one is the
    process's own, given back to the system."""
    kept = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    release, ends, killed, raised = threading.Event(), [], [], []

    def end():
        ends.append(threading.current_thread().name)
        return release.wait(5)

    monkeypatch.setattr(os, "kill", lambda pid, sig: killed.append((pid, sig)))
    monkeypatch.setattr(signal, "raise_signal", raised.append)
    stop = StdioStop(end)
    try:
        stop.install()
        assert signal.getsignal(signal.SIGINT) == stop.on_signal
        stop.on_signal(signal.SIGTERM, None)
        stop.on_signal(signal.SIGTERM, None)
        release.set()
        _until(lambda: killed, seconds=5)
        assert (ends, killed) == (["mcp-stop"], [(os.getpid(), signal.SIGTERM)])
        assert raised == []
        stop.on_signal(signal.SIGTERM, None)
        assert raised == [signal.SIGTERM]
        assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL
    finally:
        for sig, handler in kept.items():
            signal.signal(sig, handler)


def test_a_stop_that_ends_the_process_by_itself_raises_no_signal(monkeypatch):
    monkeypatch.setattr(os, "kill", None)
    stop = StdioStop(lambda: False)
    stop._stop(signal.SIGTERM)
    assert not stop._ended
