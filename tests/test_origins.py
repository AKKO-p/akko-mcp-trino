"""akko_mcp_trino.origins: a web page's request is refused unless its origin is listed.

The rule is the guard's, so it holds whatever the version of the MCP SDK, for every transport,
and before the token is read."""

import dataclasses

import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from akko_mcp_trino.audit import InMemoryAudit
from akko_mcp_trino.auth import Principal
from akko_mcp_trino.config import Config
from akko_mcp_trino.metrics import Metrics
from akko_mcp_trino.middleware import AuthIdentityMiddleware
from akko_mcp_trino.origins import allowed_origins, canonical, problems
from akko_mcp_trino.transport_security import transport_security_for

LISTED = "https://app.example.com, http://localhost:6274"


class _Auth:
    def __init__(self):
        self.asked = 0

    def verify(self, headers):
        self.asked += 1
        return Principal(subject="alice")


def _served(setting="", **guard):
    app = Starlette(routes=[Route("/mcp", lambda _r: PlainTextResponse("ok"), methods=["POST"])])
    app.add_middleware(AuthIdentityMiddleware, origins=allowed_origins(setting), **guard)
    return TestClient(app)


@pytest.mark.parametrize(
    "written, compared",
    [
        ("https://app.example.com", "https://app.example.com"),
        ("HTTPS://App.Example.COM:443", "https://app.example.com"),
        ("http://localhost:80", "http://localhost"),
        ("https://app.example.com:0443", "https://app.example.com"),
        ("http://localhost:6274", "http://localhost:6274"),
        ("https://app.example.com:80", "https://app.example.com:80"),
        ("http://[::1]:3000", "http://[::1]:3000"),
        ("vscode-webview://1a2b3c", "vscode-webview://1a2b3c"),
    ],
)
def test_an_origin_is_compared_without_its_case_nor_its_default_port(written, compared):
    assert canonical(written) == compared


@pytest.mark.parametrize(
    "written",
    [
        "null",
        "*",
        "https://*",
        "https://*.example.com",
        "app.example.com",
        "https://app.example.com/",
        "https://app.example.com/mcp",
        "https://user@app.example.com",
        "https://app.example.com:0",
        "https://app.example.com:65536",
        "https://app.example.com https://evil.example",
        "https://éxample.com",
        "",
    ],
)
def test_what_is_no_origin_is_never_one(written):
    assert canonical(written) is None


def test_a_setting_that_lists_no_origin_refuses_to_start(monkeypatch):
    monkeypatch.setenv("MCP_ALLOWED_ORIGINS", f"{LISTED}, *, https://app.example.com/")
    found = [one for one in Config.from_env().problems() if "MCP_ALLOWED_ORIGINS" in one]
    assert len(found) == 2 and "'*'" in found[0] and "'https://app.example.com/'" in found[1]
    assert problems(LISTED) == [] and problems("") == []


def test_a_request_without_an_origin_passes():
    assert _served().post("/mcp").status_code == 200
    # A proxy that removes the header may leave it empty.
    assert _served().post("/mcp", headers={"Origin": ""}).status_code == 200


@pytest.mark.parametrize(
    "origin",
    [
        "https://evil.example",
        "null",
        "http://app.example.com",
        "https://app.example.com:8443",
        "https://app.example.com.evil.example",
        "https://evil.example/https://app.example.com",
        "http://localhost",
    ],
)
def test_an_origin_not_listed_is_refused_before_the_token_is_read(origin):
    auth, sink, metrics = _Auth(), InMemoryAudit(), Metrics()
    client = _served(LISTED, auth_provider=auth, audit=sink, metrics=metrics)
    r = client.post("/mcp", headers={"Origin": origin, "Authorization": "Bearer secret"})
    assert r.status_code == 403 and r.json()["error"] == "origin_not_allowed"
    assert r.headers["x-reason"] == "origin_not_allowed"
    assert "MCP_ALLOWED_ORIGINS" in r.json()["message"] and origin not in r.text
    assert auth.asked == 0
    (line,) = sink.events
    assert (line.reason, line.status, line.subject) == ("origin_not_allowed", 403, "")
    counted = metrics.refusals.labels(reason="origin_not_allowed")
    assert counted._value.get() == 1


@pytest.mark.parametrize("origin", ["https://app.example.com", "HTTP://LOCALHOST:6274"])
def test_a_listed_origin_passes(origin):
    assert _served(LISTED).post("/mcp", headers={"Origin": origin}).status_code == 200


def test_a_websocket_is_refused_whatever_it_carries():
    """A route an extension adds may be a WebSocket: the guards read HTTP requests only."""
    from starlette.routing import WebSocketRoute
    from starlette.websockets import WebSocketDisconnect

    async def never(_ws):
        raise AssertionError("the route was reached")

    app = Starlette(routes=[WebSocketRoute("/ws", never)])
    app.add_middleware(AuthIdentityMiddleware, origins=allowed_origins(LISTED))
    with pytest.raises(WebSocketDisconnect) as refused:
        with TestClient(app).websocket_connect(
            "/ws", headers={"Origin": "https://app.example.com"}
        ):
            pass
    assert refused.value.code == 1008


def test_two_origins_in_one_request_are_refused_even_listed():
    twice = [("Origin", "https://app.example.com"), ("Origin", "https://app.example.com")]
    assert _served(LISTED).post("/mcp", headers=twice).status_code == 403


def test_the_sdk_filter_accepts_the_listed_origins_too():
    """Once the Host filter is on, the SDK checks the origin again: it must agree."""
    settings = transport_security_for("mcp.example.org", LISTED)
    assert settings.allowed_origins == ["http://localhost:6274", "https://app.example.com"]
    assert transport_security_for("", LISTED).enable_dns_rebinding_protection is False


@pytest.mark.parametrize("transport", ["sse", "streamable-http"])
@pytest.mark.parametrize("hosts", ["", "testserver"])
def test_the_real_app_refuses_a_web_page_and_serves_a_listed_one(monkeypatch, transport, hosts):
    """The real SDK behind the real guard, with and without the Host filter."""
    from mcp.server.mcpserver import MCPServer

    from akko_mcp_trino.app import build_asgi_app

    monkeypatch.setenv("MCP_AUTH_REQUIRED", "false")
    config = dataclasses.replace(
        Config.from_env(), transport=transport, allowed_hosts=hosts, allowed_origins=LISTED
    )
    path = "/mcp" if transport == "streamable-http" else "/messages/"
    call = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    headers = {"Accept": "application/json, text/event-stream"}
    with TestClient(build_asgi_app(config, MCPServer("t"), auth_provider=None)) as client:

        def status(origin):
            sent = {**headers, "Origin": origin} if origin else headers
            return client.post(path, json=call, headers=sent).status_code

        assert status("https://evil.example") == 403
        # Past the guard, both are answered alike: over SSE, 400 for a message of no session.
        assert status("https://app.example.com") == status(None)
        assert status(None) == (200 if transport == "streamable-http" else 400)
