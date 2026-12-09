"""The integration test of how a call runs, for integration/execution/run.sh.

Run in the server's image, on the network of three servers and two Trinos:

* ``FROZEN``: a server in front of a Trino that accepts and never answers, with a query
  budget of ``QUERY_BUDGET`` seconds and the default bound on calls at once;
* ``CALL``: a server in front of the same frozen Trino, without a query budget, whose call
  budget is ``CALL_BUDGET`` seconds;
* ``LIVE``: a server in front of a real Trino (``TRINO_HOST``), with a narrow rate limit per
  caller (a burst of ``RATE_BURST``).

Each check prints what it measured, one JSON object a line, then ``PASS`` or ``FAIL``; the exit
code is the number of checks that failed. ``REPORT_ONLY=1`` measures without judging, to
measure a release that predates the guarantees.
"""

import asyncio
import json
import os
import sys
import time
import uuid

import httpx
import trino
from mcp.client.client import Client
from mcp.client.streamable_http import streamable_http_client

FROZEN, FROZEN_HEALTH = os.environ["FROZEN_URL"], os.environ["FROZEN_HEALTH"]
CALL = os.environ["CALL_URL"]
LIVE, LIVE_HEALTH = os.environ["LIVE_URL"], os.environ["LIVE_HEALTH"]
TRINO_HOST = os.environ["TRINO_HOST"]
QUERY_BUDGET = float(os.environ["QUERY_BUDGET"])
CALL_BUDGET = float(os.environ["CALL_BUDGET"])
READY_TIMEOUT = float(os.environ["READY_TIMEOUT"])
RATE_BURST = int(os.environ["RATE_BURST"])
REPORT_ONLY = os.environ.get("REPORT_ONLY") == "1"
MODERN, LEGACY = "2026-07-28", "legacy"
failed = 0


def report(check: str, ok: bool, **measured: object) -> None:
    global failed
    print(json.dumps({"check": check, **measured}, ensure_ascii=False))
    if REPORT_ONLY:
        print(f"MEASURED {check}")
        return
    print(f"{'PASS' if ok else 'FAIL'} {check}")
    failed += not ok


def text_of(result) -> str:
    return "".join(getattr(c, "text", "") for c in result.content)


def kind_of(result) -> str:
    try:
        return str(json.loads(text_of(result)).get("kind", ""))
    except ValueError:
        return ""


async def timed_call(url: str, tool: str, args: dict, mode: str = MODERN):
    """One tool call by a fresh MCP client: (seconds, result or exception)."""
    start = time.perf_counter()
    try:
        async with Client(streamable_http_client(url), mode=mode) as client:
            result = await client.call_tool(tool, args)
        return time.perf_counter() - start, result
    except Exception as exc:  # noqa: BLE001 - measured, not raised
        return time.perf_counter() - start, exc


# ---- (a) /health answers while /ready waits on a frozen Trino


async def health_while_ready_waits() -> None:
    async with httpx.AsyncClient(timeout=200) as http:

        async def ready():
            start = time.perf_counter()
            r = await http.get(f"{FROZEN_HEALTH}/ready")
            return time.perf_counter() - start, r.status_code, r.text[:120]

        pending = asyncio.ensure_future(ready())
        await asyncio.sleep(0.3)
        health = []
        for _ in range(5):
            start = time.perf_counter()
            try:
                r = await http.get(f"{FROZEN_HEALTH}/health", timeout=3)
                health.append((round(time.perf_counter() - start, 3), r.status_code))
            except httpx.TimeoutException:
                health.append((3.0, "timeout"))
            await asyncio.sleep(0.2)
        ready_s, ready_status, ready_body = await pending
    worst = max(s for s, _ in health)
    report(
        "health_while_ready_waits",
        worst < 0.1 and ready_status == 503 and ready_s <= READY_TIMEOUT + 0.5,
        health_s=health,
        ready_s=round(ready_s, 2),
        ready_status=ready_status,
        ready_body=ready_body,
    )


# ---- (b) and (c) a frozen Trino: busy past the bound, never a queue; the budgets held


async def saturation(calls: int, probe_after: float) -> None:
    """``calls`` slow calls at once on the frozen Trino, then, ``probe_after`` seconds later, a
    call that needs no Trino (a DELETE the read-only guard refuses) and tools/list."""
    start = time.perf_counter()
    slow = [
        asyncio.ensure_future(timed_call(FROZEN, "execute_query", {"sql": "SELECT 1"}))
        for _ in range(calls)
    ]
    await asyncio.sleep(probe_after)
    probe_s, probe = await timed_call(
        FROZEN, "execute_query", {"sql": "DELETE FROM tpch.tiny.nation"}
    )
    list_start = time.perf_counter()
    async with Client(streamable_http_client(FROZEN), mode=MODERN) as client:
        await client.list_tools()
    list_s = time.perf_counter() - list_start
    done = await asyncio.gather(*slow)
    kinds: dict[str, int] = {}
    budgets = []
    for seconds, result in done:
        kind = kind_of(result) if not isinstance(result, Exception) else type(result).__name__
        kinds[kind] = kinds.get(kind, 0) + 1
        if kind == "time_budget":
            budgets.append(seconds)
    probe_kind = kind_of(probe) if not isinstance(probe, Exception) else type(probe).__name__
    report(
        "no_queue_past_the_bound",
        probe_s < 0.5 and probe_kind in ("busy", "read_only") and kinds.get("busy", 0) > 0,
        calls=calls,
        probe_after_s=probe_after,
        probe_s=round(probe_s, 2),
        probe_kind=probe_kind,
        tools_list_s=round(list_s, 2),
        kinds=kinds,
        total_s=round(time.perf_counter() - start, 1),
    )
    report(
        "query_budget_on_a_frozen_trino",
        bool(budgets) and max(abs(s - QUERY_BUDGET) for s in budgets) <= 1.0,
        query_budget_s=QUERY_BUDGET,
        first_s=round(min(budgets), 2) if budgets else None,
        last_s=round(max(budgets), 2) if budgets else None,
    )


async def call_budget() -> None:
    seconds, result = await timed_call(CALL, "execute_query", {"sql": "SELECT 1"})
    kind = kind_of(result) if not isinstance(result, Exception) else type(result).__name__
    report(
        "call_budget_on_a_frozen_trino",
        kind == "time_budget" and abs(seconds - CALL_BUDGET) <= 1.0,
        call_budget_s=CALL_BUDGET,
        answered_s=round(seconds, 2),
        kind=kind,
    )


# ---- (d) a client that leaves: its query is cancelled in Trino


def trino_states(tag: str) -> list[tuple]:
    conn = trino.dbapi.connect(host=TRINO_HOST, port=8080, user="checker")
    cur = conn.cursor()
    cur.execute(
        "SELECT query_id, state, error_code FROM system.runtime.queries "
        f"WHERE query LIKE '%{tag}%' AND query NOT LIKE '%system.runtime.queries%'"
    )
    return cur.fetchall()


async def cancelled_when_the_client_leaves(mode: str) -> None:
    tag = f"run-{uuid.uuid4().hex[:12]}"
    sql = f"SELECT count(*) FROM tpch.sf1000.lineitem WHERE comment <> '{tag}'"
    async with Client(streamable_http_client(LIVE), mode=mode) as client:
        try:
            await asyncio.wait_for(client.call_tool("execute_query", {"sql": sql}), 4)
        except (asyncio.TimeoutError, TimeoutError):
            pass
        left = time.perf_counter()
        before = await asyncio.to_thread(trino_states, tag)
    states = before
    while time.perf_counter() - left < 10:
        states = await asyncio.to_thread(trino_states, tag)
        if states and all(s[1] != "RUNNING" for s in states):
            break
        await asyncio.sleep(0.25)
    ended_s = time.perf_counter() - left
    report(
        f"cancelled_when_the_client_leaves_{mode}",
        bool(states)
        and all(s[1] == "FAILED" and s[2] == "USER_CANCELED" for s in states)
        and ended_s <= 3,
        when_left=[list(s) for s in before],
        after=[list(s) for s in states],
        ended_within_s=round(ended_s, 2),
    )


# ---- the rate limit per caller


async def rate_limit() -> None:
    outcomes = []
    async with Client(streamable_http_client(LIVE), mode=MODERN) as client:
        for _ in range(RATE_BURST + 2):
            result = await client.call_tool("list_catalogs", {})
            body = text_of(result)
            outcomes.append(
                {
                    "is_error": result.is_error,
                    "kind": kind_of(result) or "ok",
                    "retry_after_seconds": json.loads(body).get("retry_after_seconds")
                    if result.is_error
                    else None,
                }
            )
    refused = [o for o in outcomes if o["kind"] == "rate_limited"]
    report(
        "rate_limit_per_caller",
        all(o["kind"] == "ok" for o in outcomes[:RATE_BURST])
        and bool(refused)
        and all(o["is_error"] and o["retry_after_seconds"] for o in refused),
        burst=RATE_BURST,
        outcomes=outcomes,
    )


async def metrics() -> None:
    async def scrape(url: str) -> str:
        try:
            async with httpx.AsyncClient(timeout=10) as http:
                return (await http.get(f"{url}/metrics")).text
        except httpx.TimeoutException:  # a health port frozen with its loop (0.8.7)
            return "timeout"

    frozen, live = await scrape(FROZEN_HEALTH), await scrape(LIVE_HEALTH)

    def lines(body: str, name: str) -> list[str]:
        return [line for line in body.splitlines() if line.startswith(name)]

    busy = lines(frozen, 'mcp_trino_request_refusals_total{reason="busy"}')
    limited = lines(live, 'mcp_trino_request_refusals_total{reason="rate_limited"}')
    report(
        "refusals_counted",
        bool(busy) and bool(limited),
        busy=busy,
        rate_limited=limited,
        in_flight=lines(frozen, "mcp_trino_tool_calls_in_flight"),
    )


async def readiness_probe(stop: asyncio.Event, seen: list) -> None:
    """The readiness probe of a pod on the frozen server, for the whole run: /ready every 2 s,
    5 s to answer, as the chart's probe (every 10 s) but harsher. The liveness probe of the
    container (run.sh) reads /health meanwhile."""
    async with httpx.AsyncClient(timeout=5) as http:
        while not stop.is_set():
            start = time.perf_counter()
            try:
                status = (await http.get(f"{FROZEN_HEALTH}/ready")).status_code
            except httpx.TimeoutException:
                status = "timeout"
            seen.append((round(time.perf_counter() - start, 2), status))
            try:
                await asyncio.wait_for(stop.wait(), 2)
            except (asyncio.TimeoutError, TimeoutError):
                pass


async def main() -> int:
    stop, probes = asyncio.Event(), []
    prober = asyncio.ensure_future(readiness_probe(stop, probes))
    await health_while_ready_waits()
    await saturation(int(os.environ.get("SATURATE_CALLS", "45")), 3.0)
    await call_budget()
    await cancelled_when_the_client_leaves(MODERN)
    await cancelled_when_the_client_leaves(LEGACY)
    await rate_limit()
    await metrics()
    stop.set()
    await prober
    report(
        "readiness_probe_on_the_frozen_server",
        bool(probes) and all(s <= READY_TIMEOUT + 0.5 and code == 503 for s, code in probes),
        probes=len(probes),
        slowest_s=max(s for s, _ in probes) if probes else None,
        answers=sorted({str(code) for _, code in probes}),
    )
    return failed


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
