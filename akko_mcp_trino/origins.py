"""The ``Origin`` header of a request: the web page it comes from.

The MCP specification asks a server to check it, against DNS rebinding and any web page that
would talk to the server through its reader's browser. A browser writes the header itself, on
every POST (every MCP message) and on a GET to another origin, and a page cannot change it; an
MCP host that is not a browser usually sends none. A GET to the page's own origin carries none:
after DNS rebinding, only the Host header tells it apart (``MCP_ALLOWED_HOSTS``).
So a request without an origin passes, and a request with one passes only when
``MCP_ALLOWED_ORIGINS`` lists it. None is listed by default.

The guard applies the rule itself, before it reads the token: the answer does not depend on
the version of the MCP SDK, whose own check cannot be separated from its Host header filter
before 2.4.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping
from typing import Any, Optional

SETTING = "MCP_ALLOWED_ORIGINS"
ORIGIN_NOT_ALLOWED = "origin_not_allowed"
ORIGIN_MESSAGE = (
    "this server does not accept requests from this web origin: "
    f"its administrator lists the accepted ones in {SETTING}"
)
_DEFAULT_PORTS = {"http": 80, "https": 443}
# An origin as a browser writes it (RFC 6454): a scheme, a host, a port. No path, no user.
_ORIGIN = re.compile(
    r"(?P<scheme>[a-z][a-z0-9+.-]*)://(?P<host>\[[0-9a-f:.]+\]|[a-z0-9._-]+)(?::(?P<port>[0-9]{1,5}))?"
)


def _listed(setting: str) -> list[str]:
    return [entry.strip() for entry in setting.split(",") if entry.strip()]


def canonical(value: str) -> Optional[str]:
    """``value`` as origins are compared: lower case, without the default port of its scheme;
    None when it is no origin (``null``, a wildcard, a path)."""
    found = _ORIGIN.fullmatch(value.strip().lower())
    if found is None:
        return None
    scheme, host = found["scheme"], found["host"]
    port = int(found["port"]) if found["port"] else _DEFAULT_PORTS.get(scheme)
    if port is not None and not 0 < port < 65536:
        return None
    if port == _DEFAULT_PORTS.get(scheme):
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def allowed_origins(setting: str) -> frozenset[str]:
    """The origins ``MCP_ALLOWED_ORIGINS`` lists, as they are compared."""
    return frozenset(one for one in map(canonical, _listed(setting)) if one is not None)


def problems(setting: str) -> list[str]:
    """What keeps ``MCP_ALLOWED_ORIGINS`` from being applied as written."""
    return [
        f"{SETTING} lists {entry!r}: an origin is a scheme, a host and a port when it is not the "
        "default one, for example https://app.example.com, without a path nor a wildcard"
        for entry in _listed(setting)
        if canonical(entry) is None
    ]


def sent_origins(raw_headers: Iterable[tuple[bytes, bytes]]) -> list[str]:
    """The ``Origin`` headers of a request, the empty ones left out: a proxy that removes the
    header may leave it empty."""
    values = [v.decode("latin-1").strip() for k, v in raw_headers if k.lower() == b"origin"]
    return [value for value in values if value]


def refused(scope: Mapping[str, Any], allowed: Collection[str]) -> bool:
    """Whether the request comes from a web origin that is not in ``allowed``. Two origins in
    one request are refused, listed or not: no browser sends them."""
    sent = sent_origins(scope.get("headers", []))
    return bool(sent) and (len(sent) > 1 or canonical(sent[0]) not in allowed)
