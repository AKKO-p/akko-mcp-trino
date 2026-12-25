"""akko_mcp_trino.trino_client with a mocked connection: no real Trino involved."""

import logging
from dataclasses import replace
from unittest.mock import Mock

import pytest

from akko_mcp_trino import trino_client as tc
from akko_mcp_trino.__main__ import check_config
from akko_mcp_trino.config import Config
from akko_mcp_trino.identity import reset_current_bearer, set_current_bearer
from akko_mcp_trino.trino_client import (
    ImpersonationIdentity,
    JwtIdentity,
    ServiceIdentity,
    TrinoClient,
    resolve_identity,
)

_CFG = Config(
    trino_host="h",
    trino_identity_mode="service",
    query_timeout_seconds=0.0,
    call_timeout_seconds=0.0,
    trino_port=8080,
    trino_user="svc",
    trino_catalog="cat",
    max_rows=2,
    read_only=True,
    auth_enabled=False,
    server_name="x",
    health_port=3001,
    jwks_url="",
    oidc_issuer="",
    oidc_audience="",
    transport="sse",
    mcp_port=3000,
    auth_required=False,
)


class _Cur:
    description = [("a",), ("b",)]

    def __init__(self, rows):
        self._rows = rows
        self.executed = None

    def execute(self, sql, params=None):
        self.executed = (sql, params)

    def fetchmany(self, n):
        return self._rows[:n]


class _Conn:
    def __init__(self, rows):
        self._cur = _Cur(rows)

    def cursor(self):
        return self._cur


class _AsCaller:
    """A stand-in identity mode for the mechanics of a query (rows, bounds, budgets): the
    caller, no authentication. The core's own mode, ``service``, is tested on its own."""

    def __init__(self, cfg):
        self._cfg = cfg

    def describe(self):
        return []

    def connection(self, user):
        return user or self._cfg.trino_user, None

    def ping(self, client):
        client.query("SELECT 1")


def _client(cfg, **kw):
    return TrinoClient(cfg, identity=_AsCaller(cfg), **kw)


def _patch_connect(monkeypatch, rows, capture):
    import akko_mcp_trino.trino_client as tc

    def fake_connect(**kwargs):
        capture.update(kwargs)
        return _Conn(rows)

    monkeypatch.setattr(tc.trino.dbapi, "connect", fake_connect)


def test_query_returns_columns_rows_count_bounded(monkeypatch):
    cap = {}
    _patch_connect(monkeypatch, [(1, 2), (3, 4), (5, 6)], cap)
    out = _client(_CFG).query("SELECT * FROM t")
    assert out == {
        "columns": ["a", "b"],
        "rows": [[1, 2], [3, 4]],
        "row_count": 2,
        "truncated": True,
    }  # capped at max_rows=2, and it says so


def test_query_never_returns_trinos_query_statistics(monkeypatch):
    """The answer carries only columns, rows, row_count and truncated, never Trino's
    statistics of the query, whatever the cursor holds."""
    import akko_mcp_trino.trino_client as tc

    class _StatsCur(_Cur):
        stats = {"processedRows": 4242, "processedBytes": 688, "queryId": "q"}
        query_id = "q"

    monkeypatch.setattr(
        tc.trino.dbapi,
        "connect",
        lambda **k: type("C", (), {"cursor": lambda self: _StatsCur([("a",)])})(),
    )
    out = _client(_CFG).query("SELECT name FROM t")
    assert set(out) == {"columns", "rows", "row_count", "truncated"}
    assert "4242" not in repr(out) and "processed" not in repr(out)


def test_query_uses_config_identity_by_default(monkeypatch):
    cap = {}
    _patch_connect(monkeypatch, [], cap)
    _client(_CFG).query("SELECT 1")
    assert {k: cap[k] for k in ("host", "port", "user", "catalog")} == {
        "host": "h",
        "port": 8080,
        "user": "svc",
        "catalog": "cat",
    }


def test_query_propagates_explicit_user(monkeypatch):
    cap = {}
    _patch_connect(monkeypatch, [], cap)
    _client(_CFG).query("SELECT 1", user="dave_steward")
    assert cap["user"] == "dave_steward"  # the identity mode decides the Trino user


def test_query_no_description_returns_empty_columns(monkeypatch):
    import akko_mcp_trino.trino_client as tc

    class _NoDescCur(_Cur):
        description = None

    monkeypatch.setattr(
        tc.trino.dbapi,
        "connect",
        lambda **k: type("C", (), {"cursor": lambda self: _NoDescCur([])})(),
    )
    out = _client(_CFG).query("SET x=1")
    assert out["columns"] == [] and out["rows"] == []


# ---- HTTPS, TLS verification, timeout, identity modes


def _capture(monkeypatch):
    import akko_mcp_trino.trino_client as tc

    seen = {}

    def connect(**kw):
        seen.update(kw)
        return type("C", (), {"cursor": lambda self: _Cur([])})()

    monkeypatch.setattr(tc.trino.dbapi, "connect", connect)
    return seen


def _cfg(**over):
    return Config(**{**_CFG.__dict__, **over})


def test_the_connection_carries_what_the_identity_mode_says(monkeypatch):
    seen = _capture(monkeypatch)
    _client(_CFG).query("SELECT 1", user="alice")
    assert seen["http_scheme"] == "http" and seen["auth"] is None
    assert seen["user"] == "alice", "the stand-in mode names the caller"
    assert seen["verify"] is True and seen["request_timeout"] == 30.0


def test_the_core_has_four_modes_and_an_extension_may_add_or_replace_one():
    import pytest

    assert isinstance(resolve_identity(_cfg(trino_identity_mode="service")), ServiceIdentity)
    assert isinstance(resolve_identity(_jwt_cfg()), JwtIdentity)
    assert isinstance(resolve_identity(_imp_cfg()), ImpersonationIdentity)
    with pytest.raises(
        ValueError, match="expected one of \\('impersonation', 'jwt', 'oauth2', 'service'\\)"
    ):
        resolve_identity(_cfg(trino_identity_mode="per-user"))

    class _Ext:
        def identity_modes(self):
            return {"mine": _AsCaller(_CFG)}

    assert isinstance(resolve_identity(_cfg(trino_identity_mode="mine"), [_Ext()]), _AsCaller)


def test_tls_verification_can_point_at_a_ca_bundle_or_be_disabled(monkeypatch):
    seen = _capture(monkeypatch)
    _client(_cfg(trino_http_scheme="https", trino_verify="/etc/ssl/ca.pem")).query("SELECT 1")
    assert seen["verify"] == "/etc/ssl/ca.pem"
    _client(_cfg(trino_http_scheme="https", trino_verify="false")).query("SELECT 1")
    assert seen["verify"] is False


def test_request_timeout_is_configurable(monkeypatch):
    seen = _capture(monkeypatch)
    _client(_cfg(trino_request_timeout=5.5)).query("SELECT 1")
    assert seen["request_timeout"] == 5.5


def test_service_mode_runs_every_query_as_the_configured_identity_whoever_calls(monkeypatch):
    """``service``: Trino sees the identity the administrator configured, the same for
    every caller."""
    seen = _capture(monkeypatch)
    TrinoClient(_CFG).query("SELECT 1", user="alice")
    assert seen["user"] == "svc" and seen["auth"] is None


def test_service_mode_sends_the_password_by_basic_auth_over_https(monkeypatch):
    import trino.auth

    seen = _capture(monkeypatch)
    cfg = _cfg(trino_http_scheme="https", trino_password="s3cret")
    TrinoClient(cfg).query("SELECT 1", user="alice")
    assert isinstance(seen["auth"], trino.auth.BasicAuthentication)
    assert seen["user"] == "svc"


def test_service_mode_refuses_a_password_over_plain_http(monkeypatch):
    import pytest

    _capture(monkeypatch)
    cfg = _cfg(trino_password="s3cret")
    with pytest.raises(ValueError, match="TRINO_HTTP_SCHEME"):
        resolve_identity(cfg)
    with pytest.raises(ValueError, match="TRINO_HTTP_SCHEME"):
        TrinoClient(_CFG, identity=ServiceIdentity(cfg)).query("SELECT 1")


def test_service_mode_says_whether_a_password_is_set_never_which():
    with_password = ServiceIdentity(_cfg(trino_http_scheme="https", trino_password="s3cret"))
    assert with_password.describe() == [
        "trino identity: svc (password set), the same for every caller"
    ]
    assert "s3cret" not in " ".join(with_password.describe())
    assert ServiceIdentity(_CFG).describe() == [
        "trino identity: svc (no password), the same for every caller"
    ]


def test_unknown_identity_mode_is_refused(monkeypatch):
    import pytest

    _capture(monkeypatch)
    with pytest.raises(ValueError):
        TrinoClient(_cfg(trino_identity_mode="magic")).query("SELECT 1")


def test_ping_runs_a_bounded_select_1_as_the_configured_identity(monkeypatch):
    import akko_mcp_trino.trino_client as tc

    conn, cap = _Conn([(1,)]), {}
    monkeypatch.setattr(tc.trino.dbapi, "connect", lambda **kw: cap.update(kw) or conn)
    TrinoClient(_CFG).ping()
    assert conn._cur.executed == ("SELECT 1", None) and cap["user"] == "svc"


@pytest.mark.parametrize(
    "transport, scheme, message",
    [
        ("sse", "https", "stdio"),
        ("streamable-http", "https", "stdio"),
        ("stdio", "http", "https"),
    ],
)
def test_oauth2_refuses_http_transports_and_plain_http(transport, scheme, message):
    cfg = _cfg(trino_identity_mode="oauth2", transport=transport, trino_http_scheme=scheme)
    with pytest.raises(ValueError, match=message):
        resolve_identity(cfg)


def test_oauth2_reuses_auth_and_keeps_redirects_off_stdout(monkeypatch, capsys):
    cfg = _cfg(trino_identity_mode="oauth2", transport="stdio", trino_http_scheme="https")
    auth, browser, seen = Mock(), Mock(), {}
    monkeypatch.setattr(tc.trino.auth, "OAuth2Authentication", auth)
    monkeypatch.setattr(tc.webbrowser, "open_new", browser)
    monkeypatch.setattr(logging.getLogger(tc.__name__), "handlers", [logging.StreamHandler()])
    _patch_connect(monkeypatch, [], seen)
    assert check_config(cfg) == 0
    auth.assert_not_called()
    client = TrinoClient(cfg)
    client.query("SELECT 1", user="alice")
    auth.assert_called_once()
    assert seen["auth"] is auth.return_value and seen["user"] is None
    capsys.readouterr()  # Discard --check's intentional stdout output.
    redirect = auth.call_args.kwargs["redirect_auth_url_handler"]
    assert isinstance(redirect, tc.trino.auth.CompositeRedirectHandler)
    redirect("https://trino.example/login")
    browser.assert_called_once_with("https://trino.example/login")
    captured = capsys.readouterr()
    assert captured.out == "" and "https://trino.example/login" in captured.err


def _oauth2_client(monkeypatch, rows, seen):
    """A client in ``oauth2`` mode on a fake connection, the driver's login replaced."""
    cfg = _cfg(trino_identity_mode="oauth2", transport="stdio", trino_http_scheme="https")
    monkeypatch.setattr(tc.trino.auth, "OAuth2Authentication", Mock())
    conn = _Conn(rows)
    monkeypatch.setattr(tc.trino.dbapi, "connect", lambda **kw: seen.update(kw) or conn)
    return TrinoClient(cfg), conn


def test_oauth2_refuses_a_query_without_a_verified_caller(monkeypatch):
    """Outside the identity check, ``oauth2`` needs the caller an admission bound, like
    ``jwt`` and ``impersonation``: a method the door forgot fails, it never runs as the
    user who signed in."""
    seen = {}
    client, conn = _oauth2_client(monkeypatch, [("1",)], seen)
    with pytest.raises(PermissionError, match="TRINO_IDENTITY_MODE=oauth2 .* no verified caller"):
        client.query("SELECT 1")
    assert seen == {} and conn._cur.executed is None


def test_oauth2_current_user_is_the_one_query_without_a_caller(monkeypatch):
    seen = {}
    client, conn = _oauth2_client(monkeypatch, [("alice",)], seen)
    assert client.current_user() == "alice"
    assert conn._cur.executed == ("SELECT current_user", None) and seen["user"] is None
    client.ping()
    assert conn._cur.executed == ("SELECT current_user", None)


@pytest.mark.parametrize("rows", [[], [()], [(None,)], [(42,)], [("",)], [(" ",)]])
def test_oauth2_current_user_refuses_an_empty_or_invalid_trino_identity(monkeypatch, rows):
    client, _ = _oauth2_client(monkeypatch, rows, {})
    with pytest.raises(PermissionError, match="authenticated user"):
        client.current_user()


def test_current_user_is_refused_by_a_mode_that_knows_its_caller(monkeypatch):
    seen = {}
    _patch_connect(monkeypatch, [("svc",)], seen)
    with pytest.raises(ValueError, match="TRINO_IDENTITY_MODE=service does not sign in"):
        TrinoClient(_CFG).current_user()
    assert seen == {}


# ---- jwt: the caller's own token, verified again by Trino


def _as_bearer(token):
    """Run the body with ``token`` bound as the verified caller's bearer, as the door does."""
    import contextlib

    @contextlib.contextmanager
    def bound():
        t = set_current_bearer(token)
        try:
            yield
        finally:
            reset_current_bearer(t)

    return bound()


class _Exchange:
    """A stand-in for the token exchange: what it was asked, what it answers."""

    def __init__(self, answer="for-trino"):
        self.asked, self.answer = [], answer

    def describe(self):
        return ["token exchange: stand-in"]

    def token_for(self, subject_token):
        self.asked.append(subject_token)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _jwt_cfg(**over):
    base = dict(
        trino_identity_mode="jwt",
        trino_http_scheme="https",
        auth_enabled=True,
        auth_required=True,
        token_exchange_url="https://idp/token",
        token_exchange_client_id="mcp-server",
        token_exchange_client_secret="s3cret",
        token_exchange_audience="trino",
    )
    return _cfg(**{**base, **over})


def _imp_cfg(**over):
    base = dict(
        trino_identity_mode="impersonation",
        trino_http_scheme="https",
        auth_enabled=True,
        auth_required=True,
        trino_password="s3cret",
    )
    return _cfg(**{**base, **over})


def test_jwt_mode_sends_trino_an_exchanged_token_never_the_callers_own(monkeypatch):
    """The MCP authorization specification forbids token passthrough: Trino receives the
    token the identity provider issued for it in exchange for the caller's, and the query
    runs as the caller."""
    import trino.auth

    seen = _capture(monkeypatch)
    exchange = _Exchange("eyJ.for-trino")
    cfg = _jwt_cfg()
    with _as_bearer("eyJ.for-mcp"):
        TrinoClient(cfg, identity=JwtIdentity(cfg, exchange)).query("SELECT 1", user="alice")
    assert isinstance(seen["auth"], trino.auth.JWTAuthentication)
    assert seen["auth"].token == "eyJ.for-trino" and seen["user"] == "alice"
    assert exchange.asked == ["eyJ.for-mcp"], "the caller's token went to the exchange only"


def test_jwt_mode_refuses_a_query_without_a_verified_bearer(monkeypatch):
    """No token, no query: falling back to TRINO_USER would be the silent escalation this
    mode exists to prevent."""
    import pytest

    seen = _capture(monkeypatch)
    exchange = _Exchange()
    cfg = _jwt_cfg()
    with pytest.raises(PermissionError, match="TRINO_USER"):
        TrinoClient(cfg, identity=JwtIdentity(cfg, exchange)).query("SELECT 1", user="alice")
    assert seen == {} and exchange.asked == [], "nothing reached Trino nor the provider"


def test_jwt_mode_refuses_a_bearer_without_a_verified_subject(monkeypatch):
    import pytest

    seen = _capture(monkeypatch)
    cfg = _jwt_cfg()
    with _as_bearer("eyJ.for-mcp"), pytest.raises(PermissionError, match="no verified caller"):
        TrinoClient(cfg, identity=JwtIdentity(cfg, _Exchange())).query("SELECT 1", user=None)
    assert seen == {}


def test_jwt_mode_surfaces_a_refused_exchange_and_runs_nothing(monkeypatch):
    import pytest

    seen = _capture(monkeypatch)
    cfg = _jwt_cfg()
    mode = JwtIdentity(cfg, _Exchange(PermissionError("the identity provider refused")))
    with _as_bearer("eyJ.for-mcp"), pytest.raises(PermissionError, match="refused"):
        TrinoClient(cfg, identity=mode).query("SELECT 1", user="alice")
    assert seen == {}


def test_a_name_a_header_cannot_carry_is_refused_before_anything_is_sent(monkeypatch):
    """Trino reads the user's name as it is in a header, one byte a character: such a name
    passed the door, then each call failed on "'latin-1' codec can't encode"."""
    import pytest

    seen = _capture(monkeypatch)
    exchange = _Exchange("eyJ.for-trino")
    jwt_cfg, imp_cfg = _jwt_cfg(), _imp_cfg()
    modes = [(jwt_cfg, JwtIdentity(jwt_cfg, exchange)), (imp_cfg, resolve_identity(imp_cfg))]
    with _as_bearer("eyJ.for-mcp"):
        for cfg, mode in modes:
            client = TrinoClient(cfg, identity=mode)
            with pytest.raises(PermissionError, match="outside ISO-8859-1.*MCP_JWT_USER_CLAIM"):
                client.query("SELECT 1", user="\u65e5\u672c")
            assert seen == {} and exchange.asked == []
        for cfg, mode in modes:
            TrinoClient(cfg, identity=mode).query("SELECT 1", user="ren\u00e9e")
            assert seen["user"] == "ren\u00e9e", "a name the header carries is sent as it is"


def test_jwt_mode_refuses_plain_http_at_start_and_per_query():
    import pytest

    cfg = _jwt_cfg(trino_http_scheme="http")
    with pytest.raises(ValueError, match="TRINO_HTTP_SCHEME=https"):
        resolve_identity(cfg)
    with _as_bearer("eyJ.token"), pytest.raises(ValueError, match="TRINO_HTTP_SCHEME=https"):
        JwtIdentity(cfg, _Exchange()).connection("alice")


def test_modes_that_run_as_the_caller_refuse_to_start_behind_an_open_door():
    """A request without a verified token must be refused at the door (401), not reach a
    tool: both modes that run as the caller need MCP_AUTH_ENABLED and MCP_AUTH_REQUIRED."""
    import pytest

    for make in (_jwt_cfg, _imp_cfg):
        for door in ({"auth_enabled": False}, {"auth_required": False}):
            with pytest.raises(ValueError, match="MCP_AUTH_REQUIRED=true"):
                resolve_identity(make(**door))


def test_jwt_mode_refuses_to_start_without_the_token_exchange():
    import pytest

    with pytest.raises(ValueError, match="TRINO_TOKEN_EXCHANGE_URL.*impersonation"):
        resolve_identity(_jwt_cfg(token_exchange_url=""))


def test_jwt_mode_says_what_it_sends_never_a_token_nor_the_secret():
    lines = JwtIdentity(_jwt_cfg()).describe()
    assert lines == [
        "trino identity: the verified caller, with a token for Trino obtained by token "
        "exchange; the caller's own token goes to the identity provider for the "
        "exchange, never to Trino",
        "token exchange: https://idp/token as client mcp-server (secret set), audience trino",
    ]
    assert "s3cret" not in " ".join(lines)


def test_jwt_mode_sends_the_token_a_subclass_chooses_for_the_caller(monkeypatch):
    """An extension may obtain the token for Trino another way by overriding
    ``trino_token``."""
    import trino.auth

    class _ForTrino(JwtIdentity):
        def trino_token(self, bearer):
            return "for-trino:" + bearer

    seen = _capture(monkeypatch)
    cfg = _jwt_cfg()
    mode = _ForTrino(cfg)
    with _as_bearer("for-mcp"):
        TrinoClient(cfg, identity=mode).query("SELECT 1", user="alice")
    assert isinstance(seen["auth"], trino.auth.JWTAuthentication)
    assert seen["auth"].token == "for-trino:for-mcp"


def test_impersonation_runs_the_query_as_the_verified_caller_with_the_servers_account(
    monkeypatch,
):
    """Trino authenticates the server's account and runs the query as the caller it names,
    under an impersonation rule only that account has; the caller's token stays here."""
    import trino.auth

    seen = _capture(monkeypatch)
    with _as_bearer("eyJ.for-mcp"):
        TrinoClient(_imp_cfg()).query("SELECT 1", user="alice")
    assert seen["user"] == "alice"
    assert isinstance(seen["auth"], trino.auth.BasicAuthentication)
    assert seen["auth"]._username == "svc"


def test_impersonation_readiness_runs_as_the_servers_account_impersonating_no_one(monkeypatch):
    """Readiness has no caller, and must not be refused for it; it runs as the server's
    own account."""
    seen = _capture(monkeypatch)
    TrinoClient(_imp_cfg()).ping()
    assert seen["user"] == "svc" and seen["auth"]._username == "svc"


def test_impersonation_refuses_a_query_without_a_verified_caller(monkeypatch):
    import pytest

    seen = _capture(monkeypatch)
    with pytest.raises(PermissionError, match="no verified caller"):
        TrinoClient(_imp_cfg()).query("SELECT 1", user=None)
    assert seen == {}


def test_impersonation_needs_https_and_a_credential_for_the_servers_account():
    import pytest

    with pytest.raises(ValueError, match="TRINO_HTTP_SCHEME=https"):
        resolve_identity(_imp_cfg(trino_http_scheme="http", trino_password=""))
    with pytest.raises(ValueError, match="TRINO_PASSWORD, or TRINO_CLIENT_CERT"):
        resolve_identity(_imp_cfg(trino_password=""))
    assert resolve_identity(_imp_cfg()).describe() == [
        "trino identity: the verified caller, impersonated by svc (password set); "
        "Trino must allow only svc to impersonate"
    ]


def test_the_servers_account_may_authenticate_by_client_certificate(monkeypatch):
    import pytest
    import trino.auth

    seen = _capture(monkeypatch)
    cfg = _imp_cfg(trino_password="", trino_client_cert="/c.pem", trino_client_key="/k.pem")
    TrinoClient(cfg).query("SELECT 1", user="alice")
    assert isinstance(seen["auth"], trino.auth.CertificateAuthentication)
    assert "client certificate" in resolve_identity(cfg).describe()[0]
    svc = _cfg(trino_http_scheme="https", trino_client_cert="/c.pem", trino_client_key="/k.pem")
    TrinoClient(svc).query("SELECT 1", user="alice")
    assert seen["user"] == "svc" and isinstance(seen["auth"], trino.auth.CertificateAuthentication)
    with pytest.raises(ValueError, match="go together"):
        resolve_identity(_cfg(trino_http_scheme="https", trino_client_cert="/c.pem"))
    with pytest.raises(ValueError, match="TRINO_HTTP_SCHEME"):
        resolve_identity(_cfg(trino_client_cert="/c.pem", trino_client_key="/k.pem"))


class _InfoResp:
    def __init__(self, status, body):
        self.status_code, self._b = status, body

    def json(self):
        return self._b


def test_jwt_mode_readiness_asks_trinos_public_v1_info(monkeypatch):
    """No identity of its own: readiness asks /v1/info, which needs none."""
    import akko_mcp_trino.trino_client as tc

    seen = {}

    def fake_get(url, **kw):
        seen["url"], seen["verify"] = url, kw.get("verify")
        return _InfoResp(200, {"starting": False})

    monkeypatch.setattr(tc.httpx, "get", fake_get)
    cfg = _jwt_cfg(trino_port=8443, trino_verify="/ca")
    TrinoClient(cfg).ping()
    assert seen == {"url": "https://h:8443/v1/info", "verify": "/ca"}


def test_jwt_mode_is_not_ready_while_trino_starts_or_errors(monkeypatch):
    import pytest

    import akko_mcp_trino.trino_client as tc

    cfg = _jwt_cfg()
    monkeypatch.setattr(tc.httpx, "get", lambda url, **kw: _InfoResp(200, {"starting": True}))
    with pytest.raises(RuntimeError, match="starting"):
        TrinoClient(cfg).ping()
    monkeypatch.setattr(tc.httpx, "get", lambda url, **kw: _InfoResp(503, {}))
    with pytest.raises(RuntimeError, match="503"):
        TrinoClient(cfg).ping()


# ---- the source, and the client tags an extension adds


def test_every_query_names_the_server_as_source_and_carries_the_tags_it_is_given(monkeypatch):
    from akko_mcp_trino.audit import (
        bind_call,
        reset_call,
        reset_current_request_id,
        set_current_request_id,
    )

    seen = _capture(monkeypatch)
    rid = set_current_request_id("edge-42")
    _, token = bind_call("execute_query")
    try:
        _client(_CFG, tags=lambda: ["origin=x"]).query("SELECT 1", user="carol")
        assert seen["client_tags"] == ["request_id=edge-42", "tool=execute_query", "origin=x"]
        _client(replace(_CFG, trino_client_tags="off")).query("SELECT 1", user="carol")
    finally:
        reset_call(token)
        reset_current_request_id(rid)
    assert seen["source"] == "x", "the source defaults to the server name"
    assert seen["client_tags"] is None, "TRINO_CLIENT_TAGS=off sends no tag of a call"


def test_every_gate_statement_carries_the_mcp_gate_tag(monkeypatch):
    seen = _capture(monkeypatch)
    tagged = _client(_CFG, tags=lambda: ["tool=describe_table"])
    run = tc.gate_runner(tagged.query)
    run("SHOW CATALOGS", user="carol")
    assert seen["client_tags"] == ["tool=describe_table", tc.GATE_TAG]
    tagged.query("SELECT 1", user="carol")
    assert seen["client_tags"] == ["tool=describe_table"], "the tag ends with the statement"
    tc.gate_runner(_client(_CFG).query)("SHOW CATALOGS", user="carol")
    assert seen["client_tags"] == ["mcp-gate"]


def test_query_tags_nest_and_end_with_their_block(monkeypatch):
    seen = _capture(monkeypatch)
    client = _client(_CFG)
    with tc.query_tags("a"):
        with tc.query_tags("b", "c"):
            client.query("SELECT 1")
            assert seen["client_tags"] == ["a", "b", "c"]
        client.query("SELECT 1")
        assert seen["client_tags"] == ["a"]
    client.query("SELECT 1")
    assert seen["client_tags"] is None


def test_the_source_can_be_set_and_no_tag_is_sent_outside_a_call(monkeypatch):
    seen = _capture(monkeypatch)
    _client(_cfg(trino_source="agents-gateway")).query("SELECT 1")
    assert seen["source"] == "agents-gateway" and seen["client_tags"] is None


# ---- bounded results: max_rows + 1 says whether the answer was cut


class _Cancellable(_Cur):
    query_id = "q1"  # as the Trino client names a query once Trino has answered its POST

    def __init__(self, rows):
        super().__init__(rows)
        self.cancelled = 0

    def cancel(self):
        self.cancelled += 1


def _patch_cursor(monkeypatch, cursor, capture=None):
    import akko_mcp_trino.trino_client as tc

    def connect(**kw):
        if capture is not None:
            capture.update(kw)
        return type("C", (), {"cursor": lambda self: cursor})()

    monkeypatch.setattr(tc.trino.dbapi, "connect", connect)


def test_one_row_more_than_the_cap_is_read_to_know_the_answer_was_cut(monkeypatch):
    cur = _Cancellable([(1, 2), (3, 4), (5, 6)])
    _patch_cursor(monkeypatch, cur)
    out = _client(_CFG).query("SELECT * FROM t")
    assert out == {
        "columns": ["a", "b"],
        "rows": [[1, 2], [3, 4]],
        "row_count": 2,
        "truncated": True,
    }
    assert cur.cancelled == 1, "the rest of a cut answer is cancelled, not left running in Trino"


def test_an_answer_that_fits_is_not_truncated_and_nothing_is_cancelled(monkeypatch):
    cur = _Cancellable([(1, 2), (3, 4)])
    _patch_cursor(monkeypatch, cur)
    out = _client(_CFG).query("SELECT * FROM t")
    assert out["truncated"] is False and out["row_count"] == 2 and cur.cancelled == 0


def test_a_caller_may_ask_for_fewer_rows_never_more(monkeypatch):
    cur = _Cancellable([(i, i) for i in range(10)])
    _patch_cursor(monkeypatch, cur)
    cfg = _cfg(max_rows=5)
    assert _client(cfg).query("SELECT 1", max_rows=1)["rows"] == [[0, 0]]
    assert _client(cfg).query("SELECT 1", max_rows=50)["row_count"] == 5
    assert _client(cfg).query("SELECT 1", max_rows=0)["row_count"] == 5


def test_row_limit_replaces_the_cap_for_this_query_only(monkeypatch):
    """A metadata read the server builds may read past TRINO_MAX_ROWS, up to its own bound;
    the next query has the server's cap again, and max_rows still lowers the bound."""
    cur = _Cancellable([(i, i) for i in range(10)])
    _patch_cursor(monkeypatch, cur)
    client = _client(_cfg(max_rows=2))
    wide = client.query("SHOW CATALOGS", row_limit=5)
    assert wide["row_count"] == 5 and wide["truncated"] is True
    assert client.query("SHOW CATALOGS", row_limit=20) == {
        "columns": ["a", "b"],
        "rows": [[i, i] for i in range(10)],
        "row_count": 10,
        "truncated": False,
    }
    assert client.query("SELECT 1")["row_count"] == 2
    assert client.query("SELECT 1", row_limit=5, max_rows=3)["row_count"] == 3


def test_a_failed_cancel_of_a_cut_answer_does_not_hide_the_rows(monkeypatch):
    class _BadCancel(_Cancellable):
        def cancel(self):
            raise RuntimeError("already finished")

    _patch_cursor(monkeypatch, _BadCancel([(1, 2), (3, 4), (5, 6)]))
    assert _client(_CFG).query("SELECT 1")["truncated"] is True


# ---- a time budget per query, enforced by cancelling it in Trino


class _Slow(_Cancellable):
    """A cursor whose rows only come once cancelled, as a long Trino query would."""

    def __init__(self):
        import threading

        super().__init__([])
        self.stop = threading.Event()

    def fetchmany(self, n):
        assert self.stop.wait(5), "the budget never cancelled the query"
        raise RuntimeError("Query was canceled")

    def cancel(self):
        self.cancelled += 1
        self.stop.set()


def test_a_query_over_its_time_budget_is_cancelled_and_says_so(monkeypatch):
    import pytest

    cur = _Slow()
    _patch_cursor(monkeypatch, cur)
    with pytest.raises(TimeoutError, match=r"time budget of 0\.05 s"):
        _client(_cfg(query_timeout_seconds=0.05)).query("SELECT 1")
    assert cur.cancelled == 1


def test_an_error_before_the_budget_is_the_error_itself(monkeypatch):
    import pytest

    denied = {"errorType": "USER_ERROR", "message": "Access Denied: Cannot select"}

    class _Fails(_Cancellable):
        def fetchmany(self, n):
            raise tc.trino.exceptions.TrinoUserError(denied)

    cur = _Fails([])
    _patch_cursor(monkeypatch, cur)
    with pytest.raises(tc.trino.exceptions.TrinoUserError, match="Access Denied"):
        _client(_cfg(query_timeout_seconds=30)).query("SELECT 1")
    assert cur.cancelled == 0


def test_a_query_within_its_budget_is_untouched(monkeypatch):
    cur = _Cancellable([(1, 2)])
    _patch_cursor(monkeypatch, cur)
    assert _client(_cfg(query_timeout_seconds=30)).query("SELECT 1")["rows"] == [[1, 2]]
    assert cur.cancelled == 0


# ---- the deadline of a tool call bounds every query it runs


def test_past_the_calls_deadline_no_query_starts_and_the_call_knows_it(monkeypatch):
    import pytest

    import akko_mcp_trino.audit as audit
    from akko_mcp_trino.audit import CallTimeout, bind_call, reset_call

    now = [0.0]
    monkeypatch.setattr(audit.time, "monotonic", lambda: now[0])
    seen = _capture(monkeypatch)
    call, token = bind_call("a_tool", budget_seconds=10)
    try:
        now[0] = 10.5
        with pytest.raises(CallTimeout, match="time budget of 10 s"):
            _client(_CFG).query("SELECT 1", user="carol")
    finally:
        reset_call(token)
    assert call.expired is True and seen == {}, "nothing was sent to Trino"


def test_a_query_gets_what_is_left_of_the_calls_budget_when_that_is_less(monkeypatch):
    import pytest

    import akko_mcp_trino.audit as audit
    from akko_mcp_trino.audit import CallTimeout, bind_call, reset_call

    now = [0.0]
    monkeypatch.setattr(audit.time, "monotonic", lambda: now[0])
    cur = _Slow()
    _patch_cursor(monkeypatch, cur)
    call, token = bind_call("a_tool", budget_seconds=30)
    try:
        now[0] = 29.95  # 0.05 s left, the query's own budget is 30 s
        with pytest.raises(CallTimeout, match="tool call exceeded its time budget of 30 s"):
            _client(_cfg(query_timeout_seconds=30)).query("SELECT 1")
    finally:
        reset_call(token)
    assert cur.cancelled == 1 and call.expired is True


def test_the_query_budget_holds_when_it_is_the_shorter_one(monkeypatch):
    import pytest

    from akko_mcp_trino.audit import CallTimeout, bind_call, reset_call

    cur = _Slow()
    _patch_cursor(monkeypatch, cur)
    call, token = bind_call("execute_query", budget_seconds=600)
    try:
        with pytest.raises(TimeoutError, match=r"query exceeded its time budget of 0\.05 s") as e:
            _client(_cfg(query_timeout_seconds=0.05)).query("SELECT 1")
    finally:
        reset_call(token)
    assert not isinstance(e.value, CallTimeout) and call.expired is False


def test_a_query_stopped_by_its_own_timeout_leaves_the_call_alive(monkeypatch):
    """A query's own timeout, shorter than both budgets, stops that query only: a plain
    TimeoutError, and the call goes on with what is left of its budget."""
    from akko_mcp_trino.audit import CallTimeout, bind_call, reset_call

    cur = _Slow()
    _patch_cursor(monkeypatch, cur)
    call, token = bind_call("search", budget_seconds=600)
    try:
        with pytest.raises(TimeoutError, match=r"query exceeded its time budget of 0\.05 s") as e:
            _client(_cfg(query_timeout_seconds=30)).query("SELECT 1", timeout=0.05)
    finally:
        reset_call(token)
    assert not isinstance(e.value, CallTimeout) and call.expired is False
    assert cur.cancelled == 1


def test_a_query_timeout_applies_without_a_query_budget_and_never_lengthens_one(monkeypatch):
    cur = _Slow()
    _patch_cursor(monkeypatch, cur)
    with pytest.raises(TimeoutError, match=r"time budget of 0\.05 s"):
        _client(_cfg(query_timeout_seconds=0)).query("SELECT 1", timeout=0.05)
    cur = _Slow()
    _patch_cursor(monkeypatch, cur)
    with pytest.raises(TimeoutError, match=r"time budget of 0\.05 s"):
        _client(_cfg(query_timeout_seconds=0.05)).query("SELECT 1", timeout=30)


def test_a_query_timeout_past_the_calls_deadline_is_the_calls_timeout(monkeypatch):
    import akko_mcp_trino.audit as audit
    from akko_mcp_trino.audit import CallTimeout, bind_call, reset_call

    now = [0.0]
    monkeypatch.setattr(audit.time, "monotonic", lambda: now[0])
    cur = _Slow()
    _patch_cursor(monkeypatch, cur)
    call, token = bind_call("search", budget_seconds=30)
    try:
        now[0] = 29.95  # 0.05 s left of the call, the query asks for 10 s
        with pytest.raises(CallTimeout, match="tool call exceeded its time budget of 30 s"):
            _client(_cfg(query_timeout_seconds=30)).query("SELECT 1", timeout=10)
    finally:
        reset_call(token)
    assert call.expired is True and cur.cancelled == 1


def test_without_a_query_budget_the_calls_deadline_still_cancels(monkeypatch):
    import pytest

    import akko_mcp_trino.audit as audit
    from akko_mcp_trino.audit import CallTimeout, bind_call, reset_call

    now = [0.0]
    monkeypatch.setattr(audit.time, "monotonic", lambda: now[0])
    cur = _Slow()
    _patch_cursor(monkeypatch, cur)
    _, token = bind_call("execute_query", budget_seconds=5)
    try:
        now[0] = 4.95
        with pytest.raises(CallTimeout):
            _client(_CFG).query("SELECT 1")
    finally:
        reset_call(token)
    assert cur.cancelled == 1


class _BlockingStart(_Cancellable):
    """The Trino client's execute: the POST outlives the budget, then execute blocks until the
    first rows, which a query with nothing to show before its end brings only when it ends.
    A cancel before the POST is answered stops nothing (no name yet)."""

    query_id = None

    def __init__(self, post_seconds):
        import threading

        super().__init__([])
        self.post_seconds, self.stop = post_seconds, threading.Event()

    def execute(self, sql, params=None):
        import time

        time.sleep(self.post_seconds)
        self.query_id = "q1"  # Trino has answered the POST: the query has a name
        if self.stop.wait(5):
            raise RuntimeError("Query was canceled")

    def cancel(self):
        self.cancelled += 1
        if self.query_id is not None:
            self.stop.set()


def test_a_query_named_after_its_budget_ran_out_is_cancelled_as_soon_as_it_is_named(monkeypatch):
    """A cancel that comes before Trino names the query must not let the query run on for
    as long as it takes to bring its first rows."""
    import time

    import pytest

    cur = _BlockingStart(post_seconds=0.2)
    _patch_cursor(monkeypatch, cur)
    start = time.monotonic()
    with pytest.raises(TimeoutError, match=r"time budget of 0\.05 s"):
        _client(_cfg(query_timeout_seconds=0.05)).query("SELECT 1")
    assert time.monotonic() - start < 1, "cancelled once named, not after the first rows"
    assert cur.stop.is_set() and cur.cancelled >= 2, "tried before the name, then after"


class _LateStart(_Cancellable):
    """A POST /v1/statement that outlives the budget. Until Trino answers it, the query has no
    name, and a cancel has nothing to stop (the Trino client then sends no DELETE); the rows
    come afterwards as if nothing had happened."""

    def __init__(self, rows, delay):
        super().__init__(rows)
        self.delay, self.named, self.stopped = delay, False, 0

    query_id = None

    def execute(self, sql, params=None):
        import time

        time.sleep(self.delay)
        self.named, self.query_id = True, "q1"
        super().execute(sql, params)

    def fetchmany(self, n):
        self.fetched = True
        return super().fetchmany(n)

    def cancel(self):
        self.cancelled += 1
        self.stopped += self.named


def test_a_budget_spent_before_trino_names_the_query_still_refuses_the_answer(monkeypatch):
    import pytest

    cur = _LateStart([(1, 2)], delay=0.2)
    _patch_cursor(monkeypatch, cur)
    with pytest.raises(TimeoutError, match=r"time budget of 0\.05 s"):
        _client(_cfg(query_timeout_seconds=0.05)).query("SELECT 1")
    assert cur.stopped == 1, "once Trino has named the query, it is cancelled"
    assert not hasattr(cur, "fetched"), "no row is read past the budget"


def test_a_call_whose_budget_ran_out_during_the_post_knows_it_expired(monkeypatch):
    import pytest

    from akko_mcp_trino.audit import CallTimeout, bind_call, reset_call

    cur = _LateStart([(1, 2)], delay=0.2)
    _patch_cursor(monkeypatch, cur)
    call, token = bind_call("a_tool", budget_seconds=0.05)
    try:
        with pytest.raises(CallTimeout):
            _client(_CFG).query("SELECT 1")
    finally:
        reset_call(token)
    assert call.expired is True and cur.stopped == 1


def test_rows_that_arrive_once_the_budget_is_spent_are_refused(monkeypatch):
    """The budget runs out while the last page is read, and the cancel comes too late to fail
    the fetch: the rows are there, the budget is not, and the answer is refused all the same."""
    import pytest

    class _LastPageLate(_Cancellable):
        def fetchmany(self, n):
            import time

            time.sleep(0.2)
            return super().fetchmany(n)

    cur = _LastPageLate([(1, 2)])
    _patch_cursor(monkeypatch, cur)
    with pytest.raises(TimeoutError, match="and was cancelled"):
        _client(_cfg(query_timeout_seconds=0.05)).query("SELECT 1")
    assert cur.cancelled >= 1


# ---- what the server itself must know is read past the row cap, never past a limit


def test_every_row_reads_on_from_the_next_row_while_the_cap_cuts_a_page():
    from akko_mcp_trino.trino_client import every_row

    table = [[i] for i in range(7)]
    sent = []

    def query(sql):
        sent.append(sql)
        start = int(sql.split(" OFFSET ")[1].split()[0]) if " OFFSET " in sql else 0
        stop = int(sql.rsplit(" LIMIT ", 1)[1]) if " LIMIT " in sql else len(table)
        rows = table[start:][:stop]
        return {"rows": rows[:3], "truncated": len(rows) > 3}

    assert every_row(query, "SELECT n FROM t ORDER BY n") == table
    assert sent == [
        "SELECT n FROM t ORDER BY n",
        "SELECT n FROM t ORDER BY n OFFSET 3",
        "SELECT n FROM t ORDER BY n OFFSET 6",
    ]
    sent.clear()
    assert every_row(query, "SELECT n FROM t ORDER BY n", 4) == table[:4]
    assert sent == [
        "SELECT n FROM t ORDER BY n LIMIT 4",
        "SELECT n FROM t ORDER BY n OFFSET 3 LIMIT 1",
    ]


def test_every_row_stops_on_a_cut_page_that_brings_nothing():
    from akko_mcp_trino.trino_client import every_row

    assert every_row(lambda sql: {"rows": [], "truncated": True}, "SELECT 1") == []


# ---- a cancellation: a statement in flight stopped at once, when its caller no longer needs it


def test_a_cancellation_stops_a_running_query_at_once_in_trino(monkeypatch):
    import threading
    import time

    cur = _Slow()
    _patch_cursor(monkeypatch, cur)
    stop = tc.Cancellation()
    out = {}

    def ask():
        try:
            _client(_CFG).query("SELECT 1", cancel=stop)
        except Exception as e:  # noqa: BLE001 - what the query raised, read below
            out["error"] = e

    worker = threading.Thread(target=ask)
    worker.start()
    time.sleep(0.1)
    started = time.monotonic()
    stop.cancel()
    worker.join(5)
    assert not worker.is_alive() and time.monotonic() - started < 2
    assert isinstance(out["error"], tc.QueryCancelled) and cur.cancelled >= 1
    assert not isinstance(out["error"], TimeoutError), "never a time budget of the call"


def test_a_query_asked_after_its_cancellation_never_starts(monkeypatch):
    seen = []
    monkeypatch.setattr(tc.trino.dbapi, "connect", lambda **kw: seen.append(kw))
    stop = tc.Cancellation()
    stop.cancel()
    with pytest.raises(tc.QueryCancelled):
        _client(_CFG).query("SELECT 1", cancel=stop)
    assert seen == [], "no connection, no statement"


def test_a_query_that_ends_before_the_cancellation_is_not_touched(monkeypatch):
    cur = _Cancellable([(1, 2)])
    _patch_cursor(monkeypatch, cur)
    stop = tc.Cancellation()
    assert _client(_CFG).query("SELECT 1", cancel=stop)["rows"] == [[1, 2]]
    stop.cancel()
    assert cur.cancelled == 0, "a query that ended is not cancelled afterwards"


def test_a_query_registered_after_the_cancellation_is_stopped_at_once():
    stop = tc.Cancellation()
    stop.cancel()
    seen = []
    forget = stop.watch(lambda: seen.append("stopped"))
    forget()
    assert seen == ["stopped"] and stop.is_set()


class _Unnamed:
    """A cursor Trino never names (no query id): a cancel stops nothing, and its statement
    runs until ``release`` is set."""

    description = [("a",)]
    query_id = None

    def __init__(self):
        import threading

        self.release = threading.Event()
        self.executed = 0
        self.cancels = 0

    def execute(self, sql, params=None):
        self.executed += 1
        assert self.release.wait(10), "the statement was never released"

    def fetchmany(self, n):
        return []

    def cancel(self):
        self.cancels += 1


@pytest.mark.parametrize("budget", [0.0, 30.0])
def test_a_cancellation_given_between_its_check_and_its_watch_never_hangs(monkeypatch, budget):
    """The signal arrives after the query checked it and before it registered: the query
    stops before its statement, at once, and never loops on a cursor Trino did not name."""
    import threading

    class _Racing(tc.Cancellation):
        def watch(self, stop):
            self.cancel()  # given just now, as by another thread
            return super().watch(stop)

    cur = _Unnamed()
    _patch_cursor(monkeypatch, cur)
    out = {}

    def ask():
        try:
            _client(_cfg(query_timeout_seconds=budget)).query("SELECT 1", cancel=_Racing())
        except Exception as e:  # noqa: BLE001 - what the query raised, read below
            out["error"] = e

    worker = threading.Thread(target=ask, daemon=True)
    worker.start()
    worker.join(3)
    cur.release.set()
    assert not worker.is_alive(), "the query hung on its own cancellation"
    assert isinstance(out["error"], tc.QueryCancelled) and cur.executed == 0


def test_the_cancel_of_a_query_not_yet_named_is_tried_until_its_statement_ends(monkeypatch):
    """No fixed count: the cancel of a query Trino has not named is tried again for as long
    as its statement runs, and stops once the statement ends."""
    import threading
    import time

    monkeypatch.setattr(tc, "_RECANCEL_SECONDS", 0.001)
    cur = _Unnamed()
    _patch_cursor(monkeypatch, cur)
    out = {}

    def ask():
        try:
            _client(_cfg(query_timeout_seconds=0.05)).query("SELECT 1")
        except Exception as e:  # noqa: BLE001 - what the query raised, read below
            out["error"] = e

    worker = threading.Thread(target=ask, daemon=True)
    worker.start()
    time.sleep(0.6)
    early = cur.cancels
    time.sleep(0.3)
    assert cur.cancels > early, "still tried while the statement runs, past any fixed count"
    cur.release.set()
    worker.join(5)
    time.sleep(0.1)
    ended = cur.cancels
    time.sleep(0.2)
    assert cur.cancels == ended, "no try once the statement has ended"
    assert isinstance(out["error"], TimeoutError), "past its budget, the query says so"


class _NamedLate:
    """A cursor Trino names ``after`` seconds after the first cancel sent to it; its
    statement ends once a cancel reaches it named."""

    description = [("a",)]

    def __init__(self, after):
        import threading

        self.after = after
        self.first = None
        self.stopped = threading.Event()

    @property
    def query_id(self):
        import time

        if self.first is not None and time.monotonic() - self.first >= self.after:
            return "q1"
        return None

    def execute(self, sql, params=None):
        assert self.stopped.wait(10), "the statement was never cancelled"
        raise RuntimeError("Query was canceled")

    def fetchmany(self, n):
        return []

    def cancel(self):
        import time

        if self.first is None:
            self.first = time.monotonic()
        if self.query_id is not None:
            self.stopped.set()


def test_a_cancellation_stops_its_queries_side_by_side_and_returns_at_once(monkeypatch):
    """Three queries Trino names only 1 s after their first cancel: the cancellation
    returns before any of them is stopped, and they all end after about 1 s, never 3 s one
    after another. The bounds leave room for a busy machine."""
    import threading
    import time

    cursors = [_NamedLate(1.0) for _ in range(3)]
    handed = iter(cursors)
    monkeypatch.setattr(
        tc.trino.dbapi,
        "connect",
        lambda **kw: (lambda c: type("C", (), {"cursor": lambda self: c})())(next(handed)),
    )
    stop = tc.Cancellation()
    errors = []

    def ask():
        try:
            _client(_CFG).query("SELECT 1", cancel=stop)
        except Exception as e:  # noqa: BLE001 - what each query raised, read below
            errors.append(e)

    workers = [threading.Thread(target=ask, daemon=True) for _ in cursors]
    for worker in workers:
        worker.start()
    time.sleep(0.1)
    started = time.monotonic()
    stop.cancel()
    assert not any(c.stopped.is_set() for c in cursors), "cancel waits for no query"
    for worker in workers:
        worker.join(5)
    assert time.monotonic() - started < 2.5, "the longest wait, not the sum"
    assert len(errors) == 3 and all(isinstance(e, tc.QueryCancelled) for e in errors)
    stop.wait()
    assert not [t for t in threading.enumerate() if t.name.startswith("mcp-cancel")]


def test_a_stop_with_no_thread_to_spare_runs_in_the_cancelling_thread(monkeypatch):
    """When a thread cannot start (resources exhausted), the stop runs where cancel is
    called, so whoever cancels still goes on, and wait() has nothing left to join."""
    import threading

    stop = tc.Cancellation()
    seen = []
    stop.watch(lambda: seen.append(threading.current_thread().name))

    def cannot_start(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(tc.threading.Thread, "start", cannot_start)
    stop.cancel()
    monkeypatch.undo()
    stop.wait()
    assert seen == [threading.current_thread().name], "stopped inline, by the caller"


def _https_server(tmp_path):
    """A local HTTPS server with a self-signed certificate: requests to it with verify=False
    raise urllib3's InsecureRequestWarning, as requests to a Trino unverified do."""
    import datetime
    import http.server
    import ssl
    import threading

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    pem = tmp_path / "server.pem"
    pem.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        + cert.public_bytes(serialization.Encoding.PEM)
    )

    class Ok(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - the name http.server calls
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Ok)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(pem)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.mark.parametrize("verify", ["false", "true"])
def test_urllib3_repeats_nothing_for_an_unverified_trino_and_stays_as_is_otherwise(
    tmp_path, recwarn, verify
):
    """TRINO_VERIFY=false over https: the server says it once (Config.warnings, at start and
    in --check); the InsecureRequestWarning urllib3 raises at every request to Trino's host is
    silenced, for that host only. A request to another host still raises it, and with
    verification on nothing is silenced."""
    import requests
    from urllib3.exceptions import InsecureRequestWarning

    server = _https_server(tmp_path)
    try:
        port = server.server_address[1]
        cfg = _cfg(trino_host="127.0.0.1", trino_http_scheme="https", trino_verify=verify)
        TrinoClient(cfg, identity=Mock())
        TrinoClient(cfg, identity=Mock())  # a second client adds no second filter
        silenced = [f for f in __import__("warnings").filters if f[2] is InsecureRequestWarning]
        assert len(silenced) == (1 if verify == "false" else 0)
        for _ in range(3):
            requests.get(f"https://127.0.0.1:{port}/v1/statement", verify=False, timeout=5)
        to_trino = [w for w in recwarn if issubclass(w.category, InsecureRequestWarning)]
        # Verification on: urllib3's warnings reach the log as before (once or more: Python
        # may show a repeated warning once).
        assert (len(to_trino) == 0) if verify == "false" else (len(to_trino) >= 1)
        requests.get(f"https://localhost:{port}/", verify=False, timeout=5)
        other = [w for w in recwarn if issubclass(w.category, InsecureRequestWarning)]
        assert len(other) > len(to_trino)  # another host is never silenced
        said = [w for w in cfg.warnings() if w.startswith("TRINO_VERIFY=")]
        assert len(said) == (1 if verify == "false" else 0)
    finally:
        server.shutdown()


def test_nothing_is_silenced_over_http_or_with_a_ca_bundle(recwarn):
    import warnings

    from urllib3.exceptions import InsecureRequestWarning

    for over in (
        {"trino_http_scheme": "http", "trino_verify": "false"},
        {"trino_http_scheme": "https", "trino_verify": "/etc/ca.pem"},
    ):
        TrinoClient(_cfg(**over), identity=Mock())
    assert [f for f in warnings.filters if f[2] is InsecureRequestWarning] == []


@pytest.mark.parametrize(
    ("configured", "named"),
    [("[::1]", "::1"), ("Trino.Example.Internal", "trino.example.internal"), ("trino", "trino")],
)
def test_the_silenced_host_is_the_one_urllib3_names(recwarn, configured, named):
    """urllib3 names an IPv6 host without its brackets and lowers a host's case: the filter
    matches the warning for Trino's host in every form, and not another host's."""
    import warnings

    from urllib3.exceptions import InsecureRequestWarning

    TrinoClient(
        _cfg(trino_host=configured, trino_http_scheme="https", trino_verify="false"),
        identity=Mock(),
    )
    for host in (named, "other.example"):
        warnings.warn(
            f"Unverified HTTPS request is being made to host '{host}'. Adding certificate "
            "verification is strongly advised.",
            InsecureRequestWarning,
            stacklevel=1,
        )
    assert [str(w.message).split("'")[1] for w in recwarn] == ["other.example"]
