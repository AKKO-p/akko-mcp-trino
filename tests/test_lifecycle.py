"""The server's start and stop on the audit (`akko_mcp_trino.lifecycle`).

What ran and with which settings (``server_start``, ``seq`` 0), and how it ended
(``server_stop``): an auditor answers "which configuration served this call" with two lines,
without a secret in either. The real processes and their signals are in ``test_shutdown``.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import platform
from pathlib import Path

import jsonschema
import pytest
from mcp.server.mcpserver import MCPServer

from akko_mcp_trino import __version__, lifecycle
from akko_mcp_trino.audit import AuditEvent, LoggingAudit
from akko_mcp_trino.server import build_server
from tests.tool_doubles import core_config

SCHEMA = json.loads(
    (Path(__file__).resolve().parent.parent / "docs" / "audit-schema-v2.json").read_text()
)
SECRETS = {
    "user_token": "eyJ.secret-user-token",
    "trino_password": "pw-secret-1312",
    "token_exchange_client_secret": "exchange-secret-9",
    "context_canary": "canary.schema.table",
}


class _Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[dict] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(json.loads(record.getMessage()))


def _sink(**keywords) -> tuple[LoggingAudit, _Lines]:
    log = logging.getLogger("test.lifecycle")
    log.handlers[:] = []
    log.propagate = False
    log.setLevel(logging.INFO)
    lines = _Lines()
    log.addHandler(lines)
    return LoggingAudit(log, **keywords), lines


# ---- the digest of the configuration


def test_a_secret_is_set_or_unset_in_the_canonical_form_never_its_value():
    form = lifecycle.canonical(core_config(**SECRETS))
    assert {name: form[name] for name in SECRETS} == dict.fromkeys(SECRETS, "set")
    empty = lifecycle.canonical(core_config())
    assert {name: empty[name] for name in SECRETS} == dict.fromkeys(SECRETS, "unset")
    assert not any(value in json.dumps(form, default=str) for value in SECRETS.values())


def test_every_setting_of_the_core_is_in_the_canonical_form_sorted():
    form = lifecycle.canonical(core_config())
    assert list(form) == sorted(item.name for item in dataclasses.fields(core_config()))


def test_the_secret_settings_are_settings_of_the_core():
    names = {item.name for item in dataclasses.fields(core_config())}
    assert lifecycle.SECRET_SETTINGS <= names


def test_changing_a_secret_leaves_the_digest_changing_a_limit_changes_it():
    base = lifecycle.config_digest(core_config(trino_password="one"))
    assert lifecycle.config_digest(core_config(trino_password="two")) == base
    assert lifecycle.config_digest(core_config(trino_password="")) != base
    assert lifecycle.config_digest(core_config(trino_password="one", max_rows=7)) != base
    assert len(base) == 64 and int(base, 16) >= 0


# ---- the commit of the image


def test_the_commit_is_what_the_build_wrote(tmp_path):
    path = tmp_path / "BUILD"
    path.write_text("9EEAACD0123456789abcdef0123456789abcdef0\n")
    assert lifecycle.build_commit(path) == "9eeaacd0123456789abcdef0123456789abcdef0"


@pytest.mark.parametrize(
    "content", ["not a commit", "a" * 65, "abc; rm -rf /", b"\xff\xfe".decode("latin-1")]
)
def test_anything_but_a_commit_is_no_commit(tmp_path, content):
    path = tmp_path / "BUILD"
    path.write_text(content, encoding="latin-1")
    assert lifecycle.build_commit(path) == ""


def test_outside_an_image_there_is_no_commit(tmp_path):
    assert lifecycle.build_commit(tmp_path / "absent") == ""
    assert not lifecycle.BUILD_FILE.exists(), "the repository never holds a BUILD file"


# ---- the start line


def test_the_start_says_what_ran_and_with_which_settings_never_a_secret():
    config = core_config(**SECRETS, extensions="token-policy, trino-tags")
    fields = lifecycle.start_fields(config, ["list_catalogs", "execute_query"])
    assert fields["version"] == __version__ and fields["python"] == platform.python_version()
    assert fields["mcp_sdk"] and fields["trino_client"] and fields["build"] == ""
    assert fields["extensions"] == ["token-policy", "trino-tags"]
    assert fields["tools"] == ["list_catalogs", "execute_query"]
    assert fields["trino"] == {
        "address": "h:8443",
        "catalog": config.trino_catalog,
        "source": config.server_name,
        "tls_verify": "system",
        "user": "svc",  # TRINO_USER, the account every query runs as in service mode
    }
    assert fields["limits"]["max_rows"] == config.max_rows
    limits = fields["limits"]
    assert limits["max_concurrent_calls_per_caller"] == config.max_concurrent_calls_per_caller
    assert fields["config_sha256"] == lifecycle.config_digest(config)
    assert not any(value in json.dumps(fields) for value in SECRETS.values())


@pytest.mark.parametrize(
    ("mode", "account"), [("service", "svc"), ("impersonation", "svc"), ("jwt", "")]
)
def test_the_start_names_the_servers_own_trino_account_when_it_has_one(mode, account):
    # In jwt mode Trino authenticates each caller's own token: the server has no account.
    config = core_config(trino_identity_mode=mode)
    assert lifecycle.start_fields(config, [])["trino"]["user"] == account


@pytest.mark.parametrize(
    ("value", "said"),
    [("true", "system"), ("", "system"), ("false", "off"), ("/etc/ca.pem", "ca")],
)
def test_the_start_says_how_trinos_certificate_is_checked_never_where(value, said):
    fields = lifecycle.start_fields(core_config(trino_verify=value), [])
    assert fields["trino"]["tls_verify"] == said
    assert "/etc" not in json.dumps(fields)


def test_the_start_counts_the_trusted_proxies_and_a_source_of_its_own():
    fields = lifecycle.start_fields(
        core_config(trusted_proxies="10.0.0.0/8, 192.168.1.1", trino_source="agents"), []
    )
    assert (fields["trusted_proxies"], fields["trino"]["source"]) == (2, "agents")
    assert (
        lifecycle.start_fields(core_config(trusted_proxies="nonsense"), [])["trusted_proxies"] == 0
    )


def test_a_package_absent_has_no_version(monkeypatch):
    def absent(name):
        raise lifecycle.PackageNotFoundError(name)

    monkeypatch.setattr(lifecycle, "version", absent)
    fields = lifecycle.start_fields(core_config(), [])
    assert (fields["mcp_sdk"], fields["trino_client"]) == ("", "")


def test_the_server_says_the_tools_it_exposes_a_plugins_included():
    seen: list[str] = []
    build_server(
        core_config(exclude_tools="profile_table"),
        mcp_factory=lambda name, instructions=None: MCPServer(name, instructions=instructions),
        tools_exposed=seen.extend,
    )
    assert "profile_table" not in seen and "execute_query" in seen
    assert seen == [t for t in core_config().exposed_tools() if t != "profile_table"]


# ---- why a server stopped


@pytest.mark.parametrize(
    ("transport", "exc", "reason"),
    [
        ("stdio", None, "stdin_closed"),
        ("streamable-http", None, "signal"),
        ("sse", KeyboardInterrupt(), "signal"),
        ("stdio", SystemExit(0), "signal"),
        ("streamable-http", OSError("address in use"), "error"),
    ],
)
def test_why_a_server_stopped(transport, exc, reason):
    assert lifecycle.stop_reason(transport, exc) == reason


# ---- the two lines on the audit


def test_the_start_is_line_0_and_the_stop_follows_the_last_line():
    audit, out = _sink(transport="stdio")
    audit.start(lifecycle.start_fields(core_config(), ["execute_query"]))
    audit.record(AuditEvent(request_id="r1", tool="execute_query", subject="a", ok=True))
    audit.record(AuditEvent(request_id="r2", tool="execute_query", subject="a", ok=False))
    audit.stop("stdin_closed")
    start, _, _, stop = out.lines
    assert (start["event"], start["seq"], stop["event"], stop["seq"]) == (
        "server_start",
        0,
        "server_stop",
        3,
    )
    assert (stop["reason"], stop["calls"], stop["last_seq"]) == ("stdin_closed", 2, 2)
    assert stop["uptime_s"] >= 0 and start["instance"] == stop["instance"]
    for line in out.lines:
        jsonschema.Draft202012Validator(SCHEMA).validate(line)


def test_a_refusal_is_a_line_not_a_call():
    audit, out = _sink(transport="streamable-http")
    audit.record(_Refused())
    audit.stop("signal")
    assert (out.lines[-1]["calls"], out.lines[-1]["last_seq"]) == (0, 1)


def test_a_server_stops_once_whichever_path_comes_first():
    audit, out = _sink(transport="streamable-http")
    audit.stop("signal")
    audit.stop("error")
    assert [line["reason"] for line in out.lines] == ["signal"]


def test_the_schema_holds_the_start_to_seq_0_and_the_stop_to_its_reasons():
    audit, out = _sink(transport="stdio")
    audit.start(lifecycle.start_fields(core_config(), []))
    audit.stop("signal")
    validator = jsonschema.Draft202012Validator(SCHEMA)
    start, stop = out.lines
    assert not validator.is_valid({**start, "seq": 1})
    assert not validator.is_valid({**stop, "reason": "unknown"})
    assert not validator.is_valid({**start, "config_sha256": "secret"})
    assert not validator.is_valid({key: v for key, v in stop.items() if key != "last_seq"})


class _Refused:
    def as_dict(self):
        return {"ts": "2026-12-09T00:00:00.000Z", "event": "refused", "request_id": "x"}
