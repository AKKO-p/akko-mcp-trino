"""What each query of a call tells Trino (since 0.10.0): the trace token, the client info, the
tags, and, when asked, a comment before the statement. Through the real TrinoClient, the
Trino driver replaced by one that keeps what it was given."""

from __future__ import annotations

import json

import pytest

from akko_mcp_trino import __version__
from akko_mcp_trino import trino_client as tc
from akko_mcp_trino.audit import (
    bind_call,
    reset_call,
    reset_current_mcp_client,
    reset_current_request_id,
    reset_current_trace,
    set_current_mcp_client,
    set_current_request_id,
    set_current_trace,
    sql_digest,
)
from akko_mcp_trino.auth import Principal
from akko_mcp_trino.identity import reset_current_principal, set_current_principal
from akko_mcp_trino.trino_call import (
    CLIENT_INFO_HEADER,
    CLIENT_INFO_MAX_BYTES,
    TRACE_TOKEN_HEADER,
    call_headers,
    client_info,
    commented,
)
from tests.tool_doubles import core_config

TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"


class _Cursor:
    description = [("c",)]
    query_id = "q1"

    def __init__(self, sent):
        self.sent = sent

    def execute(self, sql, params=None):
        self.sent.append(sql)

    def fetchmany(self, n):
        return [(1,)]


def _driver(monkeypatch):
    """Replace the Trino driver: what each connection was given, and each statement sent."""
    connections, statements = [], []

    def connect(**kw):
        connections.append(kw)
        return type("Connection", (), {"cursor": lambda self: _Cursor(statements)})()

    monkeypatch.setattr(tc.trino.dbapi, "connect", connect)
    return connections, statements


class _Call:
    """Within a call: a request id, a tool, an MCP client, a principal and a trace."""

    def __init__(self, tool="execute_query", request_id="req-7", principal=None, trace=TRACE):
        self.tool, self.request_id, self.principal, self.trace = tool, request_id, principal, trace

    def __enter__(self):
        self.tokens = [
            set_current_request_id(self.request_id),
            set_current_mcp_client("claude-code/2.1"),
            set_current_principal(self.principal),
            set_current_trace(self.trace, "00f067aa0ba902b7" if self.trace else "", "client"),
        ]
        self.call, self.call_token = bind_call(self.tool)
        return self.call

    def __exit__(self, *_):
        reset_call(self.call_token)
        rid, client, principal, trace = self.tokens
        reset_current_trace(trace)
        reset_current_principal(principal)
        reset_current_mcp_client(client)
        reset_current_request_id(rid)


ALICE = Principal(subject="alice", client_id="mcp-host", token_id="j1")


# ---- the headers


def test_by_default_a_query_carries_the_trace_token_and_the_client_info(monkeypatch):
    connections, _ = _driver(monkeypatch)
    config = core_config(trino_identity_mode="jwt")
    with _Call(principal=ALICE):
        tc.TrinoClient(core_config()).query("SELECT 1", user="alice")
        info = json.loads(client_info(config))
    headers = connections[0]["http_headers"]
    assert headers[TRACE_TOKEN_HEADER] == "req-7"
    assert info == {
        "app": "akko-mcp-trino",
        "v": __version__,
        "request_id": "req-7",
        "tool": "execute_query",
        "mcp_client": "claude-code/2.1",
        "client_id": "mcp-host",
        "trace_id": TRACE,
    }, "no subject outside service mode: Trino's user is the person"


def test_in_service_mode_the_client_info_names_the_verified_caller():
    with _Call(principal=ALICE):
        info = json.loads(client_info(core_config(trino_identity_mode="service")))
    assert info["subject"] == "alice"


def test_without_a_verified_caller_no_subject_and_empty_fields_are_left_out():
    with _Call(principal=None, trace=""):
        info = json.loads(client_info(core_config(trino_identity_mode="service")))
    assert info == {
        "app": "akko-mcp-trino",
        "v": __version__,
        "request_id": "req-7",
        "tool": "execute_query",
        "mcp_client": "claude-code/2.1",
    }


def test_outside_a_call_only_the_app_is_said_and_no_trace_token_is_sent():
    headers = call_headers(core_config())
    assert TRACE_TOKEN_HEADER not in headers
    assert json.loads(headers[CLIENT_INFO_HEADER]) == {"app": "akko-mcp-trino", "v": __version__}


def test_off_sends_neither_header():
    with _Call(principal=ALICE):
        assert call_headers(core_config(trino_trace_token="off", trino_client_info="off")) == {}


def test_the_client_info_stays_within_its_bound_and_printable():
    wide = Principal(subject="s" * 500 + "é\n", client_id="c" * 500, token_id="")
    with _Call(principal=wide, tool="t" * 300):
        text = client_info(core_config(trino_identity_mode="service"))
    assert len(text.encode()) <= CLIENT_INFO_MAX_BYTES
    assert text.isascii() and "\n" not in text
    info = json.loads(text)
    assert info["tool"] == "other", "a tool name that is no plain token is said as other"
    assert len(info["client_id"]) == 128


def test_past_the_bound_the_declared_fields_go_first_and_the_caller_stays(monkeypatch):
    # In service mode the client info is the only place in Trino's history that names the
    # caller: past the bound, what the client declared goes first, never the subject.
    from akko_mcp_trino import trino_call

    monkeypatch.setattr(trino_call, "CLIENT_INFO_MAX_BYTES", 120)
    with _Call(principal=ALICE):
        text = trino_call.client_info(core_config(trino_identity_mode="service"))
    kept = json.loads(text)
    assert len(text) <= 120
    assert {"app", "request_id", "subject"} <= set(kept) and "mcp_client" not in kept
    assert kept["subject"] == ALICE.subject
    monkeypatch.setattr(trino_call, "CLIENT_INFO_MAX_BYTES", 70)
    with _Call(principal=ALICE):
        text = trino_call.client_info(core_config(trino_identity_mode="service"))
    assert set(json.loads(text)) == {"app", "request_id", "subject"}


def test_the_fields_that_always_stay_fit_the_bound_at_their_widest():
    quoted = Principal(subject='"' * 500, client_id='"' * 500, token_id="")
    with _Call(principal=quoted, tool="t" * 128, request_id="r" * 128):
        text = client_info(core_config(trino_identity_mode="service"))
    info = json.loads(text)
    assert len(text.encode()) <= CLIENT_INFO_MAX_BYTES
    assert info["subject"] == '"' * 128 and info["request_id"] == "r" * 128


def test_a_request_id_that_is_no_plain_token_is_never_sent():
    with _Call(request_id="a b"):
        headers = call_headers(core_config())
    assert TRACE_TOKEN_HEADER not in headers
    assert "request_id" not in json.loads(headers[CLIENT_INFO_HEADER])


# ---- the comment


def test_the_comment_is_off_by_default(monkeypatch):
    _, statements = _driver(monkeypatch)
    with _Call():
        tc.TrinoClient(core_config()).query("SELECT 1", user="alice")
    assert statements == ["SELECT 1"]


def test_on_the_comment_names_the_call_and_the_digest_is_of_the_text_sent(monkeypatch):
    from akko_mcp_trino.audit import note

    _, statements = _driver(monkeypatch)
    client = tc.TrinoClient(core_config(trino_sql_comment="on"))
    with _Call() as call:
        note(sql="SELECT 1")
        client.query("SELECT 1", user="alice")
        client.query("SHOW CATALOGS", user="alice")
    sent = "/* akko-mcp-trino request_id='req-7' tool='execute_query' */ SELECT 1"
    assert statements[0] == sent
    assert statements[1].startswith("/* akko-mcp-trino request_id='req-7'")
    assert call.sql_sha256 == sql_digest(sent), "the statement the tool noted, as sent"


def test_outside_a_call_no_comment():
    assert commented(core_config(trino_sql_comment="on"), "SELECT 1") == "SELECT 1"


@pytest.mark.parametrize("rid", ["*/ DROP TABLE x; /*", "a'b", "x y"])
@pytest.mark.parametrize("tool", ["*/x", "a'b", "execute_query"])
def test_nothing_can_close_the_comment(rid, tool):
    with _Call(request_id=rid, tool=tool):
        text = commented(core_config(trino_sql_comment="on"), "SELECT 1")
    head, _, rest = text.partition(" */ ")
    assert rest == "SELECT 1" and "*/" not in head and head.count("'") % 2 == 0
    assert "DROP" not in text


def test_without_a_request_id_the_comment_names_the_tool_only():
    with _Call(request_id=None):
        text = commented(core_config(trino_sql_comment="on"), "SELECT 1")
    assert text == "/* akko-mcp-trino tool='execute_query' */ SELECT 1"


@pytest.mark.parametrize(
    ("name", "value", "said"),
    [
        ("trino_trace_token", "on", "TRINO_TRACE_TOKEN='on'"),
        ("trino_client_info", "yes", "TRINO_CLIENT_INFO='yes'"),
        ("trino_client_tags", "1", "TRINO_CLIENT_TAGS='1'"),
        ("trino_sql_comment", "true", "TRINO_SQL_COMMENT='true'"),
    ],
)
def test_an_unknown_value_refuses_to_start(name, value, said):
    assert any(said in problem for problem in core_config(**{name: value}).problems())


def test_the_settings_are_read_from_the_environment(monkeypatch):
    from akko_mcp_trino.config import Config

    for name, value in {
        "TRINO_TRACE_TOKEN": "OFF",
        "TRINO_CLIENT_INFO": "off",
        "TRINO_CLIENT_TAGS": "off",
        "TRINO_SQL_COMMENT": "On",
    }.items():
        monkeypatch.setenv(name, value)
    config = Config.from_env()
    assert (
        config.trino_trace_token,
        config.trino_client_info,
        config.trino_client_tags,
        config.trino_sql_comment,
    ) == ("off", "off", "off", "on")


def test_a_declared_value_that_is_not_text_is_left_out():
    odd = Principal(subject="alice", client_id=None, token_id="")  # type: ignore[arg-type]
    with _Call(principal=odd):
        info = json.loads(client_info(core_config(trino_identity_mode="service")))
    assert "client_id" not in info and info["subject"] == "alice"
