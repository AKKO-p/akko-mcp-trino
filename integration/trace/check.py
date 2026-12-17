"""The calls of the traceability checks, inside the compose network. Run by run.sh.

Each step sends its calls with a request id of its own (``X-Request-Id: trace-<step>-...``),
so that verify.py finds their lines in the servers' logs, and writes what it sent to
``/out/sent.json``. Nothing here judges the lines: verify.py reads them once run.sh has
collected them.

    TRACE_STEPS=all python check.py
"""

import json
import os
import statistics
import sys
import time

import anyio
import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

KEYCLOAK = "https://keycloak:8443/realms/integration/protocol/openid-connect/token"
CA = "/certs/ca.crt"
PASSWORD = os.environ["INTEGRATION_PASSWORD"]
OUT = "/out"
# The statement whose literal must never reach a line, and the value a row returns that must
# never reach one either.
CANARY_SQL = "SELECT name FROM tpch.tiny.nation WHERE name <> 'TRACE-CANARY-SQL-7d1f' ORDER BY 1"
CANARY_VALUE = "ALGERIA"  # the first nation, read by the statement above
SERVERS = {
    "jwt": "http://mcp-jwt:3000/mcp",
    "stateful": "http://mcp-stateful:3000/mcp",
    "impersonation": "http://mcp-impersonation:3000/mcp",
    "service-token": "http://mcp-service-token:3000/mcp",
    "service": "http://mcp-service:3000/mcp",
    "edge": "http://mcp-edge:3000/mcp",
    "untrusted": "http://mcp-untrusted:3000/mcp",
    "quiet": "http://mcp-quiet:3000/mcp",
    "log-error": "http://mcp-log-error:3000/mcp",
    "log-debug": "http://mcp-log-debug:3000/mcp",
    "otel": "http://mcp-otel:3000/mcp",
    "otel-agent": "http://mcp-otel-agent:3000/mcp",
    "otel-off": "http://mcp-otel-off:3000/mcp",
    "ranger": "http://mcp-ranger:3000/mcp",
    "ranger24": "http://mcp-ranger24:3000/mcp",
}
SENT: dict[str, dict] = {}
# The trace context the client says a call belongs to, and what must never reach a line with it.
CLIENT_TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"
CLIENT_SPAN = "00f067aa0ba902b7"
GATEWAY_TRACE = "0af7651916cd43dd8448eb211c80319c"
GATEWAY_SPAN = "b7ad6b7169203331"
STATE_CANARY = "state-canary-3e9a"
BAGGAGE_CANARY = "baggage-canary-77d0"


def token(user: str, client: str = "mcp-host") -> str:
    r = httpx.post(
        KEYCLOAK,
        data={
            "grant_type": "password",
            "client_id": client,
            "username": user,
            "password": PASSWORD,
        },
        verify=CA,
        timeout=20,
    )
    r.raise_for_status()
    return r.json()["access_token"]


async def http_calls(url: str, request_id: str, bearer: str | None, modern: bool) -> dict:
    """One session of the official client: the handshake of 2025-11-25 (initialize) or the
    discovery of 2026-07-28, then two calls of execute_query."""
    headers = {"X-Request-Id": request_id}
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    sessions: list[str] = []

    async def kept(response):
        if response.headers.get("mcp-session-id"):
            sessions.append(response.headers["mcp-session-id"])

    http = create_mcp_http_client(headers=headers)
    http.event_hooks["response"].append(kept)
    async with streamable_http_client(url, http_client=http) as (read, write, *_):
        async with ClientSession(read, write) as s:
            if modern:
                await s.discover()
            else:
                await s.initialize()
            first = await s.call_tool("execute_query", {"sql": CANARY_SQL})
            second = await s.call_tool("list_catalogs", {})
            return {
                "revision": s.protocol_version,
                "session_sent": bool(sessions),
                "replies_ok": [not first.is_error, not second.is_error],
                "value_in_reply": CANARY_VALUE in (first.content[0].text if first.content else ""),
            }


async def stdio_calls(request_id: str) -> dict:
    """The server over stdio, in service mode, as a host launches it; its stderr is kept."""
    env = {
        "PATH": os.environ.get("PATH", ""),
        "MCP_TRANSPORT": "stdio",
        "MCP_LOG_FORMAT": "json",
        "TRINO_IDENTITY_MODE": "service",
        "MCP_AUTH_ENABLED": "false",
        "MCP_AUTH_REQUIRED": "false",
        "TRINO_HOST": "trino",
        "TRINO_PORT": "8443",
        "TRINO_HTTP_SCHEME": "https",
        "TRINO_VERIFY": CA,
        "TRINO_CATALOG": "tpch",
        "TRINO_USER": "mcp-service",
        "TRINO_CLIENT_CERT": "/certs/mcp-service.crt",
        "TRINO_CLIENT_KEY": "/certs/mcp-service.key",
    }
    params = StdioServerParameters(command="python", args=["-m", "akko_mcp_trino"], env=env)
    with open(f"{OUT}/mcp-stdio.log", "w") as errlog:
        async with stdio_client(params, errlog=errlog) as (read, write):
            async with ClientSession(read, write) as s:
                await s.initialize()
                first = await s.call_tool("execute_query", {"sql": CANARY_SQL})
                second = await s.call_tool("list_catalogs", {})
                return {
                    "revision": s.protocol_version,
                    "replies_ok": [not first.is_error, not second.is_error],
                    "request_id": request_id,
                }


def refused(url: str, request_id: str) -> int:
    """A request without a token to a strict door: refused before any tool runs."""
    r = httpx.post(
        url,
        headers={
            "X-Request-Id": request_id,
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        },
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        timeout=20,
    )
    return r.status_code


def client_meta() -> dict:
    """The _meta the official client writes with its own injector (the SDK's
    ``inject_trace_context``, over the OpenTelemetry API alone): the traceparent of the span
    the client is in, its tracestate, and the baggage it carries."""
    from mcp.shared._otel import inject_trace_context
    from opentelemetry import baggage, context, trace
    from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags, TraceState

    span = NonRecordingSpan(
        SpanContext(
            int(CLIENT_TRACE, 16),
            int(CLIENT_SPAN, 16),
            is_remote=False,
            trace_flags=TraceFlags(TraceFlags.SAMPLED),
            trace_state=TraceState([("vendor", STATE_CANARY)]),
        )
    )
    ctx = baggage.set_baggage("user.email", BAGGAGE_CANARY, trace.set_span_in_context(span))
    token = context.attach(ctx)
    try:
        meta: dict = {}
        inject_trace_context(meta)
    finally:
        context.detach(token)
    return meta


async def traced_call(
    url: str, request_id: str, bearer: str, meta, headers: dict, sql: str = CANARY_SQL
) -> dict:
    """One execute_query of ``sql`` with ``meta`` in its _meta and ``headers`` on every HTTP
    request; ``echoed`` is the request id the server answered the call with."""
    http = create_mcp_http_client(
        headers={"X-Request-Id": request_id, "Authorization": f"Bearer {bearer}", **headers}
    )
    echoed: list[str] = []

    async def kept(response):
        echoed.append(response.headers.get("x-request-id", ""))

    http.event_hooks["response"].append(kept)
    async with streamable_http_client(url, http_client=http) as (read, write, *_):
        async with ClientSession(read, write) as s:
            await s.initialize()
            echoed.clear()  # the call's own exchanges only
            reply = await s.call_tool("execute_query", {"sql": sql}, meta=meta)
            return {
                "meta_sent": meta,
                "headers_sent": headers,
                "reply_ok": not reply.is_error,
                "echoed": echoed[0] if echoed else "",
            }


def invalid_count(server: str) -> float:
    """The server's mcp_trino_trace_context_invalid_total, read on its health port."""
    text = httpx.get(f"http://{server}:3001/metrics", timeout=20).text
    for line in text.splitlines():
        if line.startswith("mcp_trino_trace_context_invalid_total "):
            return float(line.split()[1])
    return -1.0


def step_trace_context() -> None:
    """The trace context: the client's traceparent in _meta, a gateway's header from a trusted
    proxy only, an invalid value ignored and counted. A server that trusts no proxy takes
    neither the traceparent nor the X-Request-Id a client sends."""
    alice = token("alice")
    gateway = {"traceparent": f"00-{GATEWAY_TRACE}-{GATEWAY_SPAN}-01"}
    before = invalid_count("mcp-jwt")
    runs = [
        ("trace-context-meta", "jwt", client_meta(), {}),
        ("trace-context-header-untrusted", "untrusted", None, gateway),
        ("trace-context-edge", "edge", None, gateway),
        ("trace-context-meta-over-edge", "edge", client_meta(), gateway),
        ("trace-context-invalid", "jwt", {"traceparent": "00-not-a-trace-context-01"}, {}),
        ("trace-context-none", "jwt", None, {}),
    ]
    for rid, server, meta, headers in runs:
        SENT[rid] = {
            "server": server,
            **anyio.run(traced_call, SERVERS[server], rid, alice, meta, headers),
        }
    SENT["trace-context-invalid"]["invalid_counted"] = invalid_count("mcp-jwt") - before


def metrics_text(server: str) -> str:
    """The server's /metrics, read on its health port."""
    return httpx.get(f"http://{server}:3001/metrics", timeout=20).text


async def plain_call(url: str, request_id: str, bearer: str, sql: str) -> bool:
    """One execute_query of ``sql``; whether it answered without an error."""
    http = create_mcp_http_client(
        headers={"X-Request-Id": request_id, "Authorization": f"Bearer {bearer}"}
    )
    async with streamable_http_client(url, http_client=http) as (read, write, *_):
        async with ClientSession(read, write) as s:
            await s.initialize()
            return not (await s.call_tool("execute_query", {"sql": sql})).is_error


# The scenario of the metrics: 50 calls on the server at ERROR, of which 40 answer, 5 Trino
# refuses and 5 run past the call's time budget; 2 calls on the server at DEBUG.
METRICS_SCENARIO = {"ok": 40, "refused": 5, "timeout": 5}
SLOW_SQL = "SELECT count(*) FROM tpch.sf1000.lineitem"
REFUSED_SQL = "SELECT * FROM tpch.sf1.region"


def step_metrics_levels() -> None:
    """Metrics and levels: the calls' metrics, and the audit at the levels ERROR and DEBUG.
    The server at ERROR gets the scenario above; the one at DEBUG one call that answers and one
    Trino refuses (tpch.sf1.region, closed to alice)."""
    alice = token("alice")
    plans = {
        "log-error": [
            *[("ok", CANARY_SQL)] * METRICS_SCENARIO["ok"],
            *[("refused", REFUSED_SQL)] * METRICS_SCENARIO["refused"],
            *[("timeout", SLOW_SQL)] * METRICS_SCENARIO["timeout"],
        ],
        "log-debug": [("ok", CANARY_SQL), ("refused", REFUSED_SQL)],
    }
    for server, plan in plans.items():
        for n, (kind, sql) in enumerate(plan, 1):
            rid = f"trace-metrics-{server}-{kind}-{n:02d}"
            SENT[rid] = {
                "server": server,
                "kind": kind,
                "reply_ok": anyio.run(plain_call, SERVERS[server], rid, alice, sql),
            }
        SENT[f"metrics-{server}"] = {"text": metrics_text(f"mcp-{server}")}


# MCP_OTEL: the trace each call says it belongs to, one per server and outcome, and the query API
# of the collector the spans go to (Jaeger).
JAEGER = "http://jaeger:16686/api"
OTEL_CALLS = {
    "trace-otel-on": ("otel", "5a1f0c3e9b7d4e2a8c6b1d3f5e7a9c01", CANARY_SQL),
    "trace-otel-on-refused": ("otel", "5a1f0c3e9b7d4e2a8c6b1d3f5e7a9c02", REFUSED_SQL),
    "trace-otel-agent": ("otel-agent", "5a1f0c3e9b7d4e2a8c6b1d3f5e7a9c03", CANARY_SQL),
    "trace-otel-off": ("otel-off", "5a1f0c3e9b7d4e2a8c6b1d3f5e7a9c04", CANARY_SQL),
}


def jaeger_trace(trace_id: str, services: set[str], seconds: float = 90) -> dict:
    """The trace ``trace_id`` as the collector holds it, once it has spans of each of
    ``services``; what it holds at the end of ``seconds`` otherwise (empty when nothing)."""
    end, found = time.monotonic() + seconds, {}
    while True:
        r = httpx.get(f"{JAEGER}/traces/{trace_id}", timeout=20)
        if r.status_code == 200 and r.json().get("data"):
            found = r.json()["data"][0]
            names = {p["serviceName"] for p in found.get("processes", {}).values()}
            if services <= names:
                return found
        if time.monotonic() > end:
            return found
        time.sleep(3)


def step_otel() -> None:
    """MCP_OTEL: a call to the server with its own spans (one that answers, one Trino refuses),
    to the server under an OpenTelemetry agent with MCP_OTEL=on, then off; each trace as the
    collector holds it, Trino's spans included."""
    alice = token("alice")
    for rid, (server, trace_id, sql) in OTEL_CALLS.items():
        meta = {"traceparent": f"00-{trace_id}-{CLIENT_SPAN}-01"}
        SENT[rid] = {
            "server": server,
            "trace_id": trace_id,
            **anyio.run(traced_call, SERVERS[server], rid, alice, meta, {}, sql),
        }
    wanted = {
        "trace-otel-on": {"akko-mcp-trino", "trino"},
        "trace-otel-on-refused": {"akko-mcp-trino"},
        "trace-otel-agent": {"akko-mcp-trino-agent", "trino"},
    }
    for rid, services in wanted.items():
        trace = jaeger_trace(SENT[rid]["trace_id"], services)
        with open(f"{OUT}/otel-{rid}.json", "w") as out:
            json.dump(trace, out, indent=1)
    # The server under the agent with MCP_OTEL=off: by the time the others arrived, nothing of
    # it has, neither under the client's trace nor under its service name.
    off = jaeger_trace(OTEL_CALLS["trace-otel-off"][1], {"never"}, seconds=10)
    with open(f"{OUT}/otel-trace-otel-off.json", "w") as out:
        json.dump(off, out, indent=1)
    # The services the collector has spans of (its API v3: {"services": [...]}).
    SENT["otel-services"] = httpx.get(f"{JAEGER}/v3/services", timeout=20).json()


def step_trino_receives() -> None:
    """What Trino keeps of each query, by default (jwt, and service mode behind a token, where
    the client info names the caller), with the client's trace, and with everything off."""
    alice = token("alice")
    runs = [
        ("trace-trino-jwt", "jwt", client_meta()),
        ("trace-trino-service-token", "service-token", None),
        ("trace-trino-quiet", "quiet", None),
    ]
    for rid, server, meta in runs:
        SENT[rid] = {
            "server": server,
            **anyio.run(traced_call, SERVERS[server], rid, alice, meta, {}),
        }


def step_ranger() -> None:
    """The Ranger phase: one call through each Ranger plugin, the comment on."""
    alice = token("alice")
    for rid, server in (("trace-trino-ranger", "ranger"), ("trace-trino-ranger24", "ranger24")):
        SENT[rid] = {
            "server": server,
            **anyio.run(traced_call, SERVERS[server], rid, alice, None, {}),
        }


def step_line_v2() -> None:
    """The call line: the four identity setups, stdio and HTTP, the two revisions, a refusal."""
    alice = token("alice")
    runs = [
        ("jwt-2025", "jwt", alice, False),
        ("jwt-2026", "jwt", alice, True),
        ("stateful-2025", "stateful", alice, False),
        ("impersonation-2025", "impersonation", alice, False),
        ("service-token-2025", "service-token", alice, False),
        ("service-2026", "service", None, True),
    ]
    for name, server, bearer, modern in runs:
        rid = f"trace-line-{name}"
        SENT[rid] = {
            "server": server,
            **anyio.run(http_calls, SERVERS[server], rid, bearer, modern),
        }
    SENT["trace-line-stdio"] = {"server": "stdio", **anyio.run(stdio_calls, "trace-line-stdio")}
    rid = "trace-line-refused"
    SENT[rid] = {"server": "jwt", "status": refused(SERVERS["jwt"], rid)}


async def timed_calls(url: str, bearer: str, count: int) -> list[float]:
    """``count`` calls of execute_query in one session, after 20 not timed: seconds each."""
    http = create_mcp_http_client(headers={"Authorization": f"Bearer {bearer}"})
    async with streamable_http_client(url, http_client=http) as (read, write, *_):
        async with ClientSession(read, write) as s:
            await s.initialize()
            sql = {"sql": "SELECT name FROM tpch.tiny.nation ORDER BY nationkey"}
            for _ in range(20):
                await s.call_tool("execute_query", sql)
            spent = []
            for _ in range(count):
                start = time.perf_counter()
                reply = await s.call_tool("execute_query", sql)
                spent.append(time.perf_counter() - start)
                assert not reply.is_error, reply
            return spent


def step_perf() -> None:
    """The budget of the design: 200 calls of execute_query on tpch.tiny, p50 and p95, run
    once on the image before the change and once after (MCP_IMAGE)."""
    spent = sorted(anyio.run(timed_calls, SERVERS["jwt"], token("alice"), 200))
    result = {
        "calls": len(spent),
        "p50_ms": round(statistics.median(spent) * 1000, 2),
        "p95_ms": round(spent[int(len(spent) * 0.95) - 1] * 1000, 2),
        "mean_ms": round(statistics.fmean(spent) * 1000, 2),
    }
    SENT["perf"] = result
    with open(f"{OUT}/perf.json", "w") as out:
        json.dump(result, out)


STEPS = {
    "line-v2": step_line_v2,
    "trace-context": step_trace_context,
    "trino-receives": step_trino_receives,
    "metrics-levels": step_metrics_levels,
    "otel": step_otel,
    "ranger": step_ranger,
    "perf": step_perf,
}


def main() -> int:
    wanted = os.environ.get("TRACE_STEPS", "all")
    for name, step in STEPS.items():
        if (wanted == "all" and name not in ("perf", "ranger")) or name in wanted.split(","):
            step()
    # The Ranger phase runs after the first: its calls are added to those already sent.
    if os.path.exists(f"{OUT}/sent.json") and "ranger" in wanted.split(","):
        SENT.update({**json.load(open(f"{OUT}/sent.json")), **SENT})
    with open(f"{OUT}/sent.json", "w") as out:
        json.dump(SENT, out, indent=2, sort_keys=True)
    print(json.dumps(SENT, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
