"""akko_mcp_trino.progress: a long call says it runs, to a client that asked, and never after
its answer."""

import asyncio
import dataclasses
import socket
import threading
import time
import types

import anyio
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver import Context

from akko_mcp_trino.app import build_asgi_app
from akko_mcp_trino.config import Config
from akko_mcp_trino.progress import asked, progress_reports
from akko_mcp_trino.server import build_server


class _Session:
    def __init__(self, fails=False):
        self.sent, self.fails = [], fails

    async def report_progress(self, progress, total=None, message=None):
        if self.fails:
            raise RuntimeError("the client left")
        self.sent.append((progress, total, message))


def _ctx(session=None, method="tools/call", meta=None):
    meta = {"progress_token": "p"} if meta is None else meta
    return types.SimpleNamespace(session=session or _Session(), method=method, meta=meta)


def _run(ctx, seconds, every=0.05, error=None):
    async def call_next(_ctx):
        await asyncio.sleep(seconds)
        if error is not None:
            raise error
        return "answer"

    async def main():
        try:
            answer = await progress_reports(every)(ctx, call_next)
        finally:
            sent = len(ctx.session.sent)
            await asyncio.sleep(3 * every)
            assert len(ctx.session.sent) == sent, "a report after the answer"
        return answer

    return asyncio.run(main())


@pytest.mark.parametrize("meta", [{"progress_token": 0}, {"progressToken": "p"}])
def test_a_token_is_a_text_or_a_number_zero_included(meta):
    assert asked(_ctx(meta=meta))


@pytest.mark.parametrize(
    "ctx",
    [
        _ctx(meta={}),
        _ctx(meta={"progress_token": True}),
        _ctx(meta={"progress_token": None}),
        _ctx(meta={"progress_token": ["p"]}),
        _ctx(meta="p"),
        _ctx(method="tools/list"),
    ],
)
def test_a_client_that_did_not_ask_receives_nothing(ctx):
    assert not asked(ctx)
    assert _run(ctx, 0.12) == "answer" and ctx.session.sent == []


def test_a_long_call_reports_seconds_that_grow_and_a_short_one_nothing():
    long, short = _ctx(), _ctx()
    # Reported as they are, rounded to a tenth: the interval of the test is above it.
    assert _run(long, 0.75, every=0.2) == "answer"
    seconds = [one[0] for one in long.session.sent]
    assert len(seconds) >= 2 and seconds == sorted(set(seconds))
    assert all(
        total is None and text.startswith("running for ") for _, total, text in long.session.sent
    )
    assert _run(short, 0.0) == "answer" and short.session.sent == []


def test_a_report_that_fails_never_fails_the_call():
    assert _run(_ctx(_Session(fails=True)), 0.15) == "answer"


def test_the_error_of_a_call_is_its_own_and_ends_the_reports():
    with pytest.raises(ValueError, match="refused"):
        _run(_ctx(), 0.12, error=ValueError("refused"))


def test_a_cancelled_call_ends_its_reports():
    async def main():
        ctx = _ctx()
        never = asyncio.Event()
        call = asyncio.create_task(progress_reports(0.02)(ctx, lambda _c: never.wait()))
        await asyncio.sleep(0.07)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        sent = len(ctx.session.sent)
        await asyncio.sleep(0.06)
        assert sent and len(ctx.session.sent) == sent

    asyncio.run(main())


@pytest.mark.parametrize("value, refused", [("0", 0), ("1", 0), ("0.5", 1), ("-1", 1), ("inf", 1)])
def test_the_interval_is_one_second_or_more_or_none(monkeypatch, value, refused):
    monkeypatch.setenv("MCP_PROGRESS_SECONDS", value)
    found = [one for one in Config.from_env().problems() if "MCP_PROGRESS_SECONDS" in one]
    assert len(found) == refused


def test_no_interval_is_no_middleware(monkeypatch):
    monkeypatch.setenv("MCP_AUTH_REQUIRED", "false")
    monkeypatch.setenv("TRINO_IDENTITY_MODE", "service")
    on = Config.from_env()
    counts = [
        len(build_server(dataclasses.replace(on, progress_seconds=s))[0].middleware)
        for s in (0.0, 5.0)
    ]
    assert counts[1] == counts[0] + 1


async def _counts(ctx: Context) -> str:
    """A tool that reports its own progress."""
    for step in range(1, 5):
        await ctx.report_progress(step, 100)
        await asyncio.sleep(0.6)
    return "done"


def _named(fn, name):
    fn.__name__ = name
    return fn


@pytest.mark.parametrize("stateless", [True, False])
def test_a_real_client_reads_the_progress_of_a_slow_tool(monkeypatch, stateless):
    """The real SDK, server and client, over HTTP: a plugin's tool that holds its thread."""
    monkeypatch.setenv("MCP_AUTH_REQUIRED", "false")
    monkeypatch.setenv("TRINO_IDENTITY_MODE", "service")
    config = dataclasses.replace(
        Config.from_env(), progress_seconds=1.0, stateless_http=stateless, auth_enabled=False
    )

    def slow(mcp, _client):
        @mcp.tool()
        def slow_tool() -> str:
            """A tool that lasts."""
            time.sleep(2.6)
            return "done"

        mcp.add_tool(_counts, name="counts")
        mcp.tool(name="counts_too")(_counts)

    def slow_too(_mcp, _client, tools):
        tools.tool("Counts")(_named(_counts, "counts_three"))

    mcp, _ = build_server(config, extra_tool_registrars=[slow, slow_too])
    app = build_asgi_app(config, mcp, auth_provider=None)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    seen = []

    async def on_progress(progress, total, message):
        seen.append((progress, total, message))

    async def main():
        async with (
            streamable_http_client(f"http://127.0.0.1:{port}/mcp") as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            answer = await session.call_tool("slow_tool", {}, progress_callback=on_progress)
            assert answer.content[0].text == "done"
            for name in ("counts", "counts_too", "counts_three"):
                own = []

                async def on_own(progress, total, message, own=own):
                    own.append((progress, total))

                await session.call_tool(name, {}, progress_callback=on_own)
                assert own == [(step, 100) for step in range(1, 5)], name

    try:
        anyio.run(main)
    finally:
        server.should_exit = True
        thread.join(10)
    assert [text for _, _, text in seen] == ["running for 1 s", "running for 2 s"]
    assert seen[0][0] < seen[1][0]
