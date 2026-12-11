"""End to end, in process: the real MCPServer, the real SDK client, each transport.

Unit tests prove each piece; this proves the pieces fit the SDK we pin. The
server runs in a thread on a free port with a fake Trino connection and a real
RSA-signed JWT verified against an in-memory JWKS. Every transport the server
offers is exercised with the official client the hosts use: `sse`,
`streamable-http`, and `stdio` (a subprocess, the way Claude Desktop or Vibe
would launch it).
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time

import anyio
import httpx
import jwt as pyjwt
import pytest
import uvicorn
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp import ClientSession, MCPError
from mcp.client.sse import sse_client
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
from mcp.types import INVALID_REQUEST
from starlette.testclient import TestClient

import akko_mcp_trino
from akko_mcp_trino import auth
from akko_mcp_trino.app import build_asgi_app
from akko_mcp_trino.audit import InMemoryAudit
from akko_mcp_trino.config import Config
from akko_mcp_trino.server import build_server

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_ISS, _AUD = "https://idp.test/realms/t", "mcp"


class _FakeJwks:
    def get_signing_key_from_jwt(self, token):
        return type("K", (), {"key": _KEY.public_key()})()


def _token(user: str) -> str:
    return pyjwt.encode(
        {
            "iss": _ISS,
            "aud": _AUD,
            "exp": int(time.time()) + 600,
            "sub": user,
            "jti": f"j-{user}",
        },
        _KEY,
        algorithm="RS256",
    )


class _FakeCursor:
    """Answers any SQL with one row carrying the user Trino saw."""

    def __init__(self, user):
        self.description, self._user = [("who",), ("sql",)], user
        self._sql = ""

    def execute(self, sql, params=None):
        self._sql = sql

    def fetchone(self):
        given, self._given = getattr(self, "_given", False), True
        return None if given else self.fetchmany(1)[0]

    def fetchmany(self, n):
        return [(self._user, self._sql)]


def _fake_connect(**kw):
    return type("C", (), {"cursor": lambda self: _FakeCursor(kw.get("user"))})()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _config(transport: str, port: int) -> Config:
    return Config(
        trino_host="h",
        trino_identity_mode="service",
        query_timeout_seconds=0.0,
        call_timeout_seconds=0.0,
        trino_port=8080,
        trino_user="svc",
        trino_catalog="c",
        max_rows=10,
        read_only=True,
        auth_enabled=True,
        server_name="t",
        health_port=port + 1,
        jwks_url="https://idp.test/jwks",
        oidc_issuer=_ISS,
        oidc_audience=_AUD,
        transport=transport,
        mcp_port=port,
        auth_required=True,
        trino_http_scheme="https",
    )


@pytest.fixture(params=["sse", "streamable-http"])
def served(request, monkeypatch):
    import akko_mcp_trino.trino_client as tc

    monkeypatch.setattr(tc.trino.dbapi, "connect", _fake_connect)
    port = _free_port()
    cfg = _config(request.param, port)
    mcp, _ = build_server(cfg)
    provider = auth.JwksJwtAuth(
        cfg.jwks_url, cfg.oidc_issuer, cfg.oidc_audience, jwks_client=_FakeJwks()
    )
    app = build_asgi_app(cfg, mcp, auth_provider=provider)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    path = "/sse" if request.param == "sse" else "/mcp"
    yield request.param, f"http://127.0.0.1:{port}{path}"
    server.should_exit = True


def _open(transport, url, headers):
    """The SDK 2.x streamable client takes a configured httpx2 client, the SSE
    client still takes headers: one opener for the tests, whatever the transport."""
    if transport == "sse":
        return sse_client(url, headers=headers)
    return streamable_http_client(url, http_client=create_mcp_http_client(headers=headers))


async def _call(transport, url, headers, tool, args):
    async with _open(transport, url, headers) as streams:
        async with ClientSession(streams[0], streams[1]) as s:
            await s.initialize()
            res = await s.call_tool(tool, args)
            return res.is_error, res.content[0].text


def test_each_http_transport_admits_a_verified_caller_and_queries_as_the_configured_identity(
    served,
):
    transport, url = served
    headers = {"Authorization": f"Bearer {_token('alice')}"}
    is_err, text = anyio.run(_call, transport, url, headers, "execute_query", {"sql": "SELECT 1"})
    assert not is_err
    assert json.loads(text)["rows"][0][0] == "svc", "the query did not run as TRINO_USER"


def test_each_http_transport_sends_each_answer_once_as_text(served):
    """No output schema in tools/list, no structuredContent in a reply: the JSON comes once."""
    transport, url = served
    headers = {"Authorization": f"Bearer {_token('alice')}"}

    async def shape():
        async with _open(transport, url, headers) as streams:
            async with ClientSession(streams[0], streams[1]) as s:
                await s.initialize()
                tools = (await s.list_tools()).tools
                reply = await s.call_tool("execute_query", {"sql": "SELECT 1"})
                return [t.output_schema for t in tools], reply

    schemas, reply = anyio.run(shape)
    assert schemas == [None] * len(schemas)
    assert reply.structured_content is None
    assert json.loads(reply.content[0].text)["rows"][0][0] == "svc"


_INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 0,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "t", "version": "1"},
    },
}
_LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}


def _with(user, **extra):
    """The headers of a request of ``user``, with a token of its own each time."""
    claims = {"iss": _ISS, "aud": _AUD, "exp": int(time.time()) + 600, "sub": user, "azp": "desk"}
    token = pyjwt.encode({**claims, **extra}, _KEY, algorithm="RS256")
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-03-26",
    }


def test_a_streamable_session_belongs_to_the_caller_that_opened_it(monkeypatch):
    """Anyone with a valid token who knew the id of a session could cancel its calls or end it.
    The same caller keeps it with a renewed token."""
    cfg = Config(**{**_config("streamable-http", _free_port()).__dict__, "stateless_http": False})
    mcp, _ = build_server(cfg)
    audit = InMemoryAudit()
    provider = auth.JwksJwtAuth("unused", _ISS, _AUD, jwks_client=_FakeJwks())
    with TestClient(build_asgi_app(cfg, mcp, auth_provider=provider, audit=audit)) as client:
        opened = client.post("/mcp", json=_INITIALIZE, headers=_with("alice"))
        session = {"Mcp-Session-Id": opened.headers["mcp-session-id"]}
        for other in (_with("bob"), _with("alice", azp="another-app")):
            assert client.post("/mcp", json=_LIST, headers=other | session).status_code == 404
            assert client.delete("/mcp", headers=other | session).status_code == 404
        renewed = _with("alice", jti="renewed", exp=int(time.time()) + 1200)
        assert client.post("/mcp", json=_LIST, headers=renewed | session).status_code == 200
        assert client.delete("/mcp", headers=renewed | session).status_code == 200
    assert [(e.reason, e.subject) for e in audit.events] == [
        ("session_invalid", "bob"),
        ("session_invalid", "bob"),
        ("session_invalid", "alice"),
        ("session_invalid", "alice"),
    ]


@pytest.mark.parametrize("served", ["sse"], indirect=True)
def test_an_sse_session_belongs_to_the_caller_that_opened_it(served):
    _, url = served
    with httpx.Client(timeout=10) as client:
        with client.stream("GET", url, headers=_with("alice")) as stream:
            lines = stream.iter_lines()  # kept: the stream closes with it
            path = next(line for line in lines if line.startswith("data: ")).removeprefix("data: ")
            messages = url.removesuffix("/sse") + path
            cancel = {"jsonrpc": "2.0", "method": "notifications/cancelled"}
            cancel["params"] = {"requestId": 0}
            assert client.post(messages, json=cancel, headers=_with("bob")).status_code == 404
            renewed = _with("alice", jti="renewed")
            assert client.post(messages, json=_INITIALIZE, headers=renewed).status_code == 202


def test_each_http_transport_refuses_without_a_token(served):
    transport, url = served
    with pytest.raises(Exception):
        anyio.run(_call, transport, url, {}, "list_catalogs", {})


def test_each_http_transport_announces_the_package_version_in_initialize(served):
    transport, url = served
    headers = {"Authorization": f"Bearer {_token('alice')}"}

    async def info():
        async with _open(transport, url, headers) as streams:
            async with ClientSession(streams[0], streams[1]) as s:
                return (await s.initialize()).server_info

    server_info = anyio.run(info)
    assert server_info.version == akko_mcp_trino.__version__
    assert server_info.name == "t", "the configured server name"


def test_each_http_transport_lists_the_nine_tools(served):
    transport, url = served
    headers = {"Authorization": f"Bearer {_token('alice')}"}

    async def names():
        async with _open(transport, url, headers) as streams:
            async with ClientSession(streams[0], streams[1]) as s:
                await s.initialize()
                return sorted(t.name for t in (await s.list_tools()).tools)

    assert anyio.run(names) == sorted(
        [
            "list_catalogs",
            "list_schemas",
            "list_tables",
            "describe_schema",
            "describe_table",
            "explain_query",
            "execute_query",
            "search_columns",
            "profile_table",
        ]
    )


@pytest.mark.parametrize("identity", ["service", "oauth2"])
def test_stdio_transport_runs_as_a_subprocess_with_the_users_token(identity):
    """Claude Desktop, Cursor and Vibe launch a local server over stdio. The
    user's token comes from the environment; strict mode still applies. Service mode
    without a door, chosen explicitly here, is announced to the host in the instructions
    of the initialization, by the real SDK."""
    env = {
        **os.environ,
        "MCP_TRANSPORT": "stdio",
        "MCP_AUTH_ENABLED": "false",
        "MCP_AUTH_REQUIRED": "false",
        "TRINO_IDENTITY_MODE": identity,
        "TRINO_HTTP_SCHEME": "https",
        "TRINO_HOST": "h",
    }
    params = StdioServerParameters(command=sys.executable, args=["-m", "akko_mcp_trino"], env=env)

    async def go():
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                init = await s.initialize()
                tools = sorted(t.name for t in (await s.list_tools()).tools)
                return init.instructions, tools, init.server_info

    instructions, tools, server_info = anyio.run(go)
    assert server_info.version == akko_mcp_trino.__version__
    assert server_info.name == "trino-mcp"
    assert "execute_query" in tools
    assert instructions.startswith("WARNING")
    if identity == "service":
        assert "TRINO_IDENTITY_MODE=service" in instructions
    assert "MCP_AUTH_ENABLED=false" in instructions


_OAUTH2_SERVER = os.path.join(os.path.dirname(__file__), "oauth2_stdio_server.py")


def _oauth2_stdio(tmp_path, client_calls, refuse=False):
    """Run ``client_calls(session)`` against the ``oauth2`` stdio server of
    ``oauth2_stdio_server.py`` once discovery is done; return what it answered, what
    discovery recorded and every event of the run."""
    events = tmp_path / "events.jsonl"
    events.touch()
    env = {
        **os.environ,
        "MCP_TRANSPORT": "stdio",
        "MCP_AUTH_ENABLED": "false",
        "MCP_AUTH_REQUIRED": "false",
        "TRINO_IDENTITY_MODE": "oauth2",
        "TRINO_HTTP_SCHEME": "https",
        "TRINO_HOST": "h",
        "OAUTH2_EVENTS": str(events),
        "OAUTH2_REFUSE": "1" if refuse else "",
    }
    params = StdioServerParameters(command=sys.executable, args=[_OAUTH2_SERVER], env=env)

    def read():
        return [json.loads(line) for line in events.read_text().splitlines()]

    async def go():
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                await s.list_tools()
                await s.list_resources()
                discovery = read()
                return await client_calls(s), discovery

    answered, discovery = anyio.run(go)
    return answered, discovery, read()


def test_oauth2_stdio_on_the_real_sdk_runs_each_call_as_the_user_trino_named(tmp_path):
    """The real SDK, over stdio, with Trino faked at the driver. Discovery signs in to
    nothing. Three concurrent tool calls and a resource read sign in once, and each runs
    as the user Trino named, with the binding of its own admission: a synchronous tool
    in a worker thread, an asynchronous one, a query and a resource an extension adds.
    It fails if the middleware stops binding the call's context, or stops admitting a
    method that is not discovery."""

    async def calls(s):
        answers = {}

        async def call(name, args=None):
            result = await s.call_tool(name, args or {})
            answers[name] = json.loads(result.content[0].text)

        async with anyio.create_task_group() as group:
            group.start_soon(call, "seen_sync")
            group.start_soon(call, "seen_async")
            group.start_soon(call, "execute_query", {"sql": "SELECT 1"})
        read = await s.read_resource("test://seen")
        answers["resource"] = json.loads(read.contents[0].text)
        return answers

    answers, discovery, events = _oauth2_stdio(tmp_path, calls)
    assert discovery == [], "discovery reached Trino or a guard"
    queries = [e for e in events if "trino" in e]
    assert queries[0] == {
        "trino": "SELECT current_user",
        "user": None,
        "subject": None,
        "bound": "unbound",
    }
    assert [e["trino"] for e in queries].count("SELECT current_user") == 1
    guards = [e for e in events if "guard" in e]
    assert len(guards) == 4
    assert all(g["subject"] == "alice" and g["stdio"] for g in guards)
    bindings = {f"call-{g['guard']}" for g in guards}
    seen = [answers["seen_sync"], answers["seen_async"], answers["resource"]]
    assert all(a["subject"] == "alice" for a in seen)
    (query,) = [e for e in queries if e["trino"] != "SELECT current_user"]
    assert query["subject"] == "alice" and query["user"] is None
    assert answers["execute_query"]["rows"] == [[1]]
    assert sorted([a["bound"] for a in seen] + [query["bound"]]) == sorted(bindings)
    audits = [e for e in events if "audit" in e]
    assert sorted(e["audit"] for e in audits) == ["execute_query", "seen_async", "seen_sync"]
    assert all(e["subject"] == "alice" and e["ok"] for e in audits)


def test_oauth2_stdio_on_the_real_sdk_refused_admission_runs_nothing(tmp_path):
    """A guard that refuses answers each call an ``INVALID_REQUEST`` error with its reason
    and what to do about it; no tool runs, no query reaches Trino past the identity
    check, and the audit records nothing."""

    async def calls(s):
        refused = []
        for request in (
            s.call_tool("execute_query", {"sql": "SELECT 1"}),
            s.call_tool("seen_sync", {}),
            s.read_resource("test://seen"),
        ):
            with pytest.raises(MCPError) as raised:
                await request
            refused.append((raised.value.code, raised.value.message))
        return refused

    refused, discovery, events = _oauth2_stdio(tmp_path, calls, refuse=True)
    assert discovery == []
    message = "admission refused: test_refused: ask an administrator"
    assert refused == [(INVALID_REQUEST, message)] * 3
    assert [e["trino"] for e in events if "trino" in e] == ["SELECT current_user"]
    assert len([e for e in events if "guard" in e]) == 3
    assert [e for e in events if "audit" in e] == []


def test_a_foreign_host_header_is_served_not_refused_with_421(served):
    """In a cluster the pod is reached as a service name, on the internet as a
    public name: neither is localhost, both must be served."""
    transport, url = served
    headers = {
        "Authorization": f"Bearer {_token('alice')}",
        "Host": "akko-mcp-trino.akko.svc:3000",
    }
    is_err, text = anyio.run(_call, transport, url, headers, "execute_query", {"sql": "SELECT 1"})
    assert not is_err
    assert json.loads(text)["rows"][0][0] == "svc"


def _serve(cfg, provider):
    mcp, _ = build_server(cfg)
    app = build_asgi_app(cfg, mcp, auth_provider=provider)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=cfg.mcp_port, log_level="error")
    )
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    return server


def test_jwt_mode_on_the_real_sdk_sends_trino_the_exchanged_token_not_the_callers(monkeypatch):
    """The whole chain on the real SDK: the caller's token is verified at the door,
    exchanged at the identity provider (a stand-in here), and Trino receives the token
    issued for it, never the caller's. The integration test against Keycloak and Trino is in
    ``integration/``."""
    import akko_mcp_trino.token_exchange as te
    import akko_mcp_trino.trino_client as tc

    trino_saw, idp_saw = [], []

    def connect(**kw):
        trino_saw.append((kw["user"], kw["auth"].token))
        return _fake_connect(**kw)

    def exchange(url, **kw):
        idp_saw.append(kw["data"]["subject_token"])
        body = {"access_token": "issued-for-trino", "expires_in": 300}
        return type("R", (), {"status_code": 200, "json": lambda self: body})()

    monkeypatch.setattr(tc.trino.dbapi, "connect", connect)
    monkeypatch.setattr(te, "post_form", exchange)
    port = _free_port()
    cfg = Config(
        **{
            **_config("streamable-http", port).__dict__,
            "trino_identity_mode": "jwt",
            "token_exchange_url": "https://idp.test/token",
            "token_exchange_client_id": "mcp",
            "token_exchange_client_secret": "s",
            "token_exchange_audience": "trino",
        }
    )
    provider = auth.build_auth(cfg)
    provider._client = _FakeJwks()
    server = _serve(cfg, provider)
    try:
        caller = _token("alice")
        headers = {"Authorization": f"Bearer {caller}"}
        url = f"http://127.0.0.1:{port}/mcp"
        is_err, text = anyio.run(
            _call, "streamable-http", url, headers, "execute_query", {"sql": "SELECT 1"}
        )
    finally:
        server.should_exit = True
    assert not is_err, text
    assert trino_saw == [("alice", "issued-for-trino")]
    assert idp_saw == [caller], "the caller's token went to the identity provider only"


@pytest.mark.parametrize("read_only", [True, False])
def test_the_real_sdk_shows_hosts_the_annotation_the_read_only_setting_implies(
    monkeypatch, read_only
):
    import akko_mcp_trino.trino_client as tc

    monkeypatch.setattr(tc.trino.dbapi, "connect", _fake_connect)
    port = _free_port()
    cfg = Config(**{**_config("streamable-http", port).__dict__, "read_only": read_only})
    provider = auth.JwksJwtAuth(
        cfg.jwks_url, cfg.oidc_issuer, cfg.oidc_audience, jwks_client=_FakeJwks()
    )
    server = _serve(cfg, provider)
    headers = {"Authorization": f"Bearer {_token('alice')}"}

    async def annotations():
        url = f"http://127.0.0.1:{port}/mcp"
        async with _open("streamable-http", url, headers) as streams:
            async with ClientSession(streams[0], streams[1]) as s:
                await s.initialize()
                return {t.name: t.annotations for t in (await s.list_tools()).tools}

    try:
        found = anyio.run(annotations)
    finally:
        server.should_exit = True
    assert found["execute_query"].read_only_hint is read_only
    assert found["execute_query"].destructive_hint is (not read_only)
    assert found["list_tables"].read_only_hint is True


def test_the_real_transport_audits_each_refusal_and_the_call_says_who_and_which_client(
    monkeypatch,
):
    """The real SDK app and client: a valid call, then the refusals of the door and of the
    transport behind it, each one audit line with its reason, never the token."""
    import httpx

    import akko_mcp_trino.trino_client as tc
    from akko_mcp_trino.audit import InMemoryAudit
    from akko_mcp_trino.metrics import Metrics

    class _NamedCursor(_FakeCursor):
        query_id = "20261128_091502_00007_abcde"

    monkeypatch.setattr(
        tc.trino.dbapi,
        "connect",
        lambda **kw: type("C", (), {"cursor": lambda self: _NamedCursor(kw.get("user"))})(),
    )
    port = _free_port()
    cfg = Config(
        **{
            **_config("streamable-http", port).__dict__,
            "allowed_hosts": f"127.0.0.1:{port}",
            # Sessions, so that an unknown session id is refused (404) and audited: without a
            # session (MCP_STATELESS_HTTP, the default), the transport has none to refuse.
            "stateless_http": False,
        }
    )
    sink, metrics = InMemoryAudit(), Metrics()
    mcp, _ = build_server(cfg, audit=sink)
    provider = auth.JwksJwtAuth(
        cfg.jwks_url, cfg.oidc_issuer, cfg.oidc_audience, jwks_client=_FakeJwks()
    )
    app = build_asgi_app(cfg, mcp, auth_provider=provider, audit=sink, metrics=metrics)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    url = f"http://127.0.0.1:{port}/mcp"
    token = _token("alice")
    try:
        anyio.run(
            _call,
            "streamable-http",
            url,
            {"Authorization": f"Bearer {token}"},
            "execute_query",
            {"sql": "SELECT 1"},
        )
        forged = token[:-4] + "AAAA"
        mcp_headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        with httpx.Client() as http:
            assert http.post(url, json=ping).status_code == 401
            assert (
                http.post(url, json=ping, headers={"Authorization": f"Bearer {forged}"}).status_code
                == 401
            )
            good = {"Authorization": f"Bearer {token}", **mcp_headers}
            assert (
                http.post(url, json=ping, headers={**good, "Host": "evil.example"}).status_code
                == 421
            )
            assert (
                http.post(
                    url, json=ping, headers={**good, "mcp-session-id": "inventee"}
                ).status_code
                == 404
            )
    finally:
        server.should_exit = True
    calls = [e.as_dict() for e in sink.events if e.as_dict()["event"] == "tool_call"]
    refused = [e.as_dict() for e in sink.events if e.as_dict()["event"] == "refused"]
    (call,) = calls
    assert (call["subject"], call["trino_user"], call["identity_mode"]) == (
        "alice",
        "svc",
        "service",
    )
    assert call["query_ids"] == ["20261128_091502_00007_abcde"]
    assert call["client_ip"] == "127.0.0.1" and call["mcp_client"].startswith("mcp")
    assert [(r["reason"], r["status"]) for r in refused] == [
        ("missing_token", 401),
        ("bad_signature", 401),
        ("host_not_allowed", 421),
        ("session_invalid", 404),
    ]
    assert all(r["client_ip"] == "127.0.0.1" and r["request_id"] for r in refused)
    assert [r["subject"] for r in refused] == ["", "", "alice", "alice"]
    assert token not in json.dumps([e.as_dict() for e in sink.events])
    body = metrics.render()[0].decode()
    assert 'mcp_trino_request_refusals_total{reason="host_not_allowed"} 1.0' in body


# ---- the audit line of 0.10.0 over the real SDK: revision, JSON-RPC id, session digest


def _audited_server(transport: str, stateless: bool, trusted_proxies: str = "", metrics=None):
    """A served server whose audit is kept in memory; returns its url, audit and server."""
    import akko_mcp_trino.trino_client as tc
    from akko_mcp_trino.audit import InMemoryAudit

    port = _free_port()
    cfg = _config(transport, port)
    cfg = Config(
        **{**cfg.__dict__, "stateless_http": stateless, "trusted_proxies": trusted_proxies}
    )
    audit = InMemoryAudit()
    mcp, _ = build_server(cfg, audit=audit, metrics=metrics)
    provider = auth.JwksJwtAuth(
        cfg.jwks_url, cfg.oidc_issuer, cfg.oidc_audience, jwks_client=_FakeJwks()
    )
    app = build_asgi_app(cfg, mcp, auth_provider=provider, audit=audit, metrics=metrics)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    assert tc.trino.dbapi.connect is _fake_connect
    path = "/sse" if transport == "sse" else "/mcp"
    return f"http://127.0.0.1:{port}{path}", audit, server


@pytest.mark.parametrize(
    "transport, stateless, modern",
    [
        ("streamable-http", False, False),  # 2025-11-25, a session
        ("streamable-http", True, False),  # 2025-11-25, no session
        ("streamable-http", True, True),  # 2026-07-28, no session by design
        ("sse", False, False),  # 2025-11-25, the SSE session
    ],
)
def test_a_call_line_names_the_revision_the_json_rpc_id_and_a_digest_of_the_session(
    monkeypatch, transport, stateless, modern
):
    import akko_mcp_trino.trino_client as tc
    from akko_mcp_trino.audit import session_digest

    monkeypatch.setattr(tc.trino.dbapi, "connect", _fake_connect)
    url, audit, server = _audited_server(transport, stateless)
    headers = {"Authorization": f"Bearer {_token('alice')}"}

    sessions: list[str] = []

    async def kept(response):
        sessions.append(response.headers.get("mcp-session-id", ""))

    def opened():
        if transport == "sse":
            return sse_client(url, headers=headers)
        http = create_mcp_http_client(headers=headers)
        http.event_hooks["response"].append(kept)
        return streamable_http_client(url, http_client=http)

    async def go():
        async with opened() as streams:
            async with ClientSession(streams[0], streams[1]) as s:
                if modern:
                    await s.discover()
                else:
                    await s.initialize()
                await s.call_tool("execute_query", {"sql": "SELECT 1"})
                return s.protocol_version

    try:
        revision = anyio.run(go)
        session_id = next((sent for sent in sessions if sent), "")
    finally:
        server.should_exit = True
    [line] = [e.as_dict() for e in audit.events]
    assert line["protocol_version"] == revision
    assert revision == ("2026-07-28" if modern else "2025-11-25")
    assert line["rpc_id"].isdigit(), line["rpc_id"]
    assert line["token_id"] == "j-alice" and line["sql_sha256"]
    if transport == "sse":
        assert len(line["mcp_session"]) == 16
    elif stateless:
        assert line["mcp_session"] == ""
    else:
        assert line["mcp_session"] == session_digest(session_id)
        assert session_id not in json.dumps(line)


# ---- the trace context (since 0.10.0)

_TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"
_PARENT = "00f067aa0ba902b7"
_TRACEPARENT = f"00-{_TRACE}-{_PARENT}-01"
_GATEWAY_TRACE = "0af7651916cd43dd8448eb211c80319c"
_GATEWAY_TRACEPARENT = f"00-{_GATEWAY_TRACE}-b7ad6b7169203331-01"


def _traced_call(monkeypatch, transport, *, modern=False, meta=None, header=None, proxies=""):
    """One execute_query by a real MCP client, with ``meta`` in the call's ``_meta`` and
    ``header`` as the HTTP traceparent; the call's line and the server's metrics."""
    import akko_mcp_trino.trino_client as tc
    from akko_mcp_trino.metrics import Metrics

    monkeypatch.setattr(tc.trino.dbapi, "connect", _fake_connect)
    metrics = Metrics()
    url, audit, server = _audited_server(transport, True, proxies, metrics)
    headers = {"Authorization": f"Bearer {_token('alice')}"}
    if header is not None:
        headers["traceparent"] = header

    def opened():
        if transport == "sse":
            return sse_client(url, headers=headers)
        return streamable_http_client(url, http_client=create_mcp_http_client(headers=headers))

    async def go():
        async with opened() as streams:
            async with ClientSession(streams[0], streams[1]) as s:
                await (s.discover() if modern else s.initialize())
                await s.call_tool("execute_query", {"sql": "SELECT 1"}, meta=meta)

    try:
        anyio.run(go)
    finally:
        server.should_exit = True
    [line] = [e.as_dict() for e in audit.events]
    invalid = metrics.registry.get_sample_value("mcp_trino_trace_context_invalid_total")
    return line, invalid


@pytest.mark.parametrize(
    "transport, modern",
    [("streamable-http", False), ("streamable-http", True), ("sse", False)],
)
def test_the_clients_traceparent_in_meta_reaches_the_line_never_its_state_or_baggage(
    monkeypatch, transport, modern
):
    meta = {
        "traceparent": _TRACEPARENT,
        "tracestate": "vendor=state-canary-5c1",
        "baggage": "user.email=baggage-canary@example.org",
    }
    line, invalid = _traced_call(monkeypatch, transport, modern=modern, meta=meta)
    assert (line["trace_id"], line["parent_span_id"], line["trace_origin"]) == (
        _TRACE,
        _PARENT,
        "client",
    )
    assert "canary" not in json.dumps(line) and invalid == 0


def test_without_a_trace_context_the_line_makes_none_up(monkeypatch):
    line, invalid = _traced_call(monkeypatch, "streamable-http")
    assert (line["trace_id"], line["parent_span_id"], line["trace_origin"]) == ("", "", "")
    assert invalid == 0


@pytest.mark.parametrize(
    "value",
    [
        "01-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",  # another version
        "00-4BF92F3577B34DA6A3CE929D0E0E4736-00F067AA0BA902B7-01",  # upper case
        "00-00000000000000000000000000000000-00f067aa0ba902b7-01",  # a trace id of zeros
        "00-4bf92f3577b34da6a3ce929d0e0e4736-0000000000000000-01",  # a parent id of zeros
        "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01-extra",
        "not a traceparent",
    ],
)
def test_an_invalid_traceparent_in_meta_is_ignored_and_counted(monkeypatch, value):
    line, invalid = _traced_call(monkeypatch, "streamable-http", meta={"traceparent": value})
    assert (line["trace_id"], line["trace_origin"]) == ("", "") and invalid == 1


def test_the_gateways_header_is_read_from_a_trusted_proxy_only(monkeypatch):
    trusted, _ = _traced_call(
        monkeypatch, "streamable-http", header=_GATEWAY_TRACEPARENT, proxies="127.0.0.1/32"
    )
    assert (trusted["trace_id"], trusted["trace_origin"]) == (_GATEWAY_TRACE, "edge")
    untrusted, invalid = _traced_call(monkeypatch, "streamable-http", header=_GATEWAY_TRACEPARENT)
    assert (untrusted["trace_id"], untrusted["trace_origin"]) == ("", "") and invalid == 0
    other, _ = _traced_call(
        monkeypatch, "streamable-http", header=_GATEWAY_TRACEPARENT, proxies="10.0.0.0/8"
    )
    assert other["trace_origin"] == ""


def test_the_clients_meta_comes_before_the_gateways_header(monkeypatch):
    line, _ = _traced_call(
        monkeypatch,
        "streamable-http",
        meta={"traceparent": _TRACEPARENT},
        header=_GATEWAY_TRACEPARENT,
        proxies="127.0.0.1/32",
    )
    assert (line["trace_id"], line["trace_origin"]) == (_TRACE, "client")


def test_an_invalid_meta_falls_back_on_the_gateway_and_an_invalid_header_is_counted(monkeypatch):
    line, invalid = _traced_call(
        monkeypatch,
        "streamable-http",
        meta={"traceparent": "garbage"},
        header=_GATEWAY_TRACEPARENT,
        proxies="127.0.0.1/32",
    )
    assert (line["trace_id"], line["trace_origin"], invalid) == (_GATEWAY_TRACE, "edge", 1)
    line, invalid = _traced_call(
        monkeypatch, "streamable-http", header="00-garbage", proxies="127.0.0.1/32"
    )
    # Every HTTP request of the session carried the header: each one counts.
    assert line["trace_origin"] == "" and invalid >= 1
