"""The trace context of a call (since 0.10.0): parsed, never made up, ignored when invalid.

The real MCP client and server, with the context in ``_meta`` or in a gateway's header, are in
``test_integration_transports``; here are the parser and the bindings alone.
"""

from __future__ import annotations

from types import SimpleNamespace

import anyio
import pytest
from starlette.testclient import TestClient

from akko_mcp_trino.audit import current_trace, edge_trace, parse_traceparent
from akko_mcp_trino.middleware import AuthIdentityMiddleware
from akko_mcp_trino.server import bind_mcp_client

TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"
PARENT = "00f067aa0ba902b7"


@pytest.mark.parametrize(
    ("value", "ids"),
    [
        (f"00-{TRACE}-{PARENT}-01", (TRACE, PARENT)),
        (f"00-{TRACE}-{PARENT}-00", (TRACE, PARENT)),
        (f"01-{TRACE}-{PARENT}-01", None),
        (f"00-{TRACE.upper()}-{PARENT}-01", None),
        (f"00-{'0' * 32}-{PARENT}-01", None),
        (f"00-{TRACE}-{'0' * 16}-01", None),
        (f"00-{TRACE}-{PARENT}-1", None),
        (f" 00-{TRACE}-{PARENT}-01", None),
        ("", None),
        (None, None),
        (42, None),
    ],
)
def test_only_a_valid_traceparent_of_version_00_gives_ids(value, ids):
    assert parse_traceparent(value) == ids


def test_without_metrics_an_invalid_traceparent_in_meta_is_still_ignored():
    seen = []

    async def call_next(ctx):
        seen.append(current_trace())

    anyio.run(bind_mcp_client, SimpleNamespace(meta={"traceparent": "garbage"}), call_next)
    anyio.run(bind_mcp_client, SimpleNamespace(meta=None), call_next)
    assert seen == [("", "", ""), ("", "", "")]
    assert current_trace() == ("", "", "")


def _door(**keywords):
    seen = []

    async def app(scope, receive, send):
        seen.append(edge_trace())
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    door = AuthIdentityMiddleware(app, auth_provider=None, require_auth=False, **keywords)
    return TestClient(door, client=("10.1.2.3", 50000)), seen


def test_without_metrics_an_invalid_header_of_a_trusted_proxy_is_still_ignored():
    import ipaddress

    client, seen = _door(trusted_proxies=(ipaddress.ip_network("10.0.0.0/8"),))
    client.get("/mcp", headers={"traceparent": "garbage"})
    client.get("/mcp", headers={"traceparent": f"00-{TRACE}-{PARENT}-01"})
    client.get("/mcp")
    assert seen == [("", ""), (TRACE, PARENT), ("", "")]
    assert edge_trace() == ("", "")


def test_two_headers_from_a_trusted_proxy_are_ignored():
    import ipaddress

    client, seen = _door(trusted_proxies=(ipaddress.ip_network("10.0.0.0/8"),))
    value = f"00-{TRACE}-{PARENT}-01"
    client.get("/mcp", headers=[("traceparent", value), ("traceparent", value)])
    assert seen == [("", "")]
