"""The server's start and stop on the audit: what ran, with which settings, and how it ended.

An auditor asks which configuration served a call. The audit answers with two lines a
process writes on ``mcp.audit``, around its calls:

* ``server_start`` (``seq`` 0), as the server is ready to serve: the package's version and
  the commit the image was built from (``build``), the versions of Python, of the MCP SDK and
  of the Trino client, the transport, the identity mode, the door, the extensions, the tools
  exposed, the limits, where Trino is and under which account of its own (``trino.user``,
  ``TRINO_USER`` in ``service`` and ``impersonation`` modes), and ``config_sha256``, the
  SHA-256 of a canonical form of the configuration;
* ``server_stop``, as it stops: why (``signal``, ``stdin_closed``, ``error``), after how long,
  how many tool calls it answered, and the ``seq`` of its last line before this one.

``config_sha256`` never hashes a secret: the digest of a weak password is cracked offline. In
the canonical form, every secret is ``set`` or ``unset``: changing a secret leaves the digest
as it was, changing a limit changes it. It covers the settings of the core (``Config``), not
the ones an extension or a context provider reads from the environment on its own.

The commit comes from the image: its build writes it in the package (``BUILD_FILE``), and
nothing at run time can change it. Outside an image, ``build`` is empty. The digest of the
image is not known inside the container: read it from the platform
(``status.containerStatuses[].imageID`` on Kubernetes).
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import platform
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, Iterable

from . import __version__
from .audit import SERVER_START, SERVER_STOP
from .config import Config, proxy_networks
from .extensions import extension_names

__all__ = [
    "SERVER_START",
    "SERVER_STOP",
    "build_commit",
    "service_account",
    "config_digest",
    "start_fields",
    "stop_reason",
]
# Why a server stopped.
STOP_SIGNAL = "signal"
STOP_STDIN_CLOSED = "stdin_closed"
STOP_ERROR = "error"
# The settings whose value never reaches the digest, only whether they are set.
SECRET_SETTINGS = frozenset(
    {"user_token", "trino_password", "token_exchange_client_secret", "context_canary"}
)
# The file the image's build writes the commit to, beside the package's modules.
BUILD_FILE = Path(__file__).with_name("BUILD")
# The longest commit a line keeps: a full SHA-256 commit id.
BUILD_CHARS = 64


def build_commit(path: Path = BUILD_FILE) -> str:
    """The commit the image was built from, as its build wrote it: hexadecimal only, at most
    ``BUILD_CHARS`` characters; empty outside an image or for anything else."""
    try:
        text = path.read_text(encoding="ascii").strip().lower()
    except (OSError, UnicodeDecodeError):
        return ""
    if len(text) > BUILD_CHARS or not all(c in "0123456789abcdef" for c in text):
        return ""
    return text


def canonical(config: Config) -> dict[str, Any]:
    """The configuration as its digest reads it: every field by name, sorted, each secret
    ``set`` or ``unset``."""
    form: dict[str, Any] = {}
    for item in dataclasses.fields(config):
        value = getattr(config, item.name)
        if item.name in SECRET_SETTINGS:
            value = "set" if value else "unset"
        form[item.name] = value
    return dict(sorted(form.items()))


def config_digest(config: Config) -> str:
    """The SHA-256 of the canonical form of ``config``, in hexadecimal."""
    text = json.dumps(canonical(config), separators=(",", ":"), sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _version_of(package: str) -> str:
    try:
        return version(package)
    except PackageNotFoundError:
        return ""


def _tls_verify(value: str) -> str:
    """How the server checks Trino's certificate: ``system`` (the system's authorities),
    ``off``, or ``ca`` (a bundle the configuration names)."""
    lowered = value.strip().lower()
    if lowered in ("", "true", "1", "yes"):
        return "system"
    if lowered in ("false", "0", "no"):
        return "off"
    return "ca"


def _proxies(value: str) -> int:
    try:
        return len(proxy_networks(value))
    except ValueError:
        return 0


def service_account(config: Config) -> str:
    """The account the server authenticates to Trino with, ``TRINO_USER``: in ``service`` mode
    every query runs as it, in ``impersonation`` it runs the queries as the caller; empty in
    ``jwt`` mode, where Trino authenticates each caller's own token and the server has no
    account of its own (and in any mode an extension adds, whose account the server cannot
    know)."""
    if config.trino_identity_mode in ("service", "impersonation"):
        return config.trino_user
    return ""


def stop_reason(transport: str, exc: BaseException | None) -> str:
    """Why a server stopped, from how its serving ended: ``exc`` None is the end of stdin over
    stdio, a signal over HTTP (the transport returns once a signal shut it down); an
    interruption or an exit asked for is a signal; any other exception is an error."""
    if exc is None:
        return STOP_STDIN_CLOSED if transport == "stdio" else STOP_SIGNAL
    if isinstance(exc, (KeyboardInterrupt, SystemExit)):
        return STOP_SIGNAL
    return STOP_ERROR


def start_fields(config: Config, tools: Iterable[str]) -> dict[str, Any]:
    """The fields of the ``server_start`` line of a server configured by ``config`` that
    exposes ``tools``; never a secret, never a value read."""
    return {
        "version": __version__,
        "build": build_commit(),
        "python": platform.python_version(),
        "mcp_sdk": _version_of("mcp"),
        "trino_client": _version_of("trino"),
        "identity_mode": config.trino_identity_mode,
        "auth_required": config.auth_required,
        "audit_required": config.audit_required,
        "trusted_proxies": _proxies(config.trusted_proxies),
        "extensions": extension_names(config.extensions),
        "tools": list(tools),
        "limits": {
            "max_rows": config.max_rows,
            "query_timeout_s": config.query_timeout_seconds,
            "call_timeout_s": config.call_timeout_seconds,
            "max_concurrent_calls": config.max_concurrent_calls,
            "rate_limit_caller": config.rate_limit_caller_per_minute,
            "rate_limit_client": config.rate_limit_client_per_minute,
            "max_concurrent_calls_per_caller": config.max_concurrent_calls_per_caller,
        },
        "trino": {
            "address": f"{config.trino_host}:{config.trino_port}",
            "catalog": config.trino_catalog,
            "source": config.trino_source or config.server_name,
            "tls_verify": _tls_verify(config.trino_verify),
            "user": service_account(config),
        },
        "otel": config.otel,
        "config_sha256": config_digest(config),
    }
