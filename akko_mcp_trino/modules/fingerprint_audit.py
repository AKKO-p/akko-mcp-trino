"""fingerprint-audit: an alias since 0.10.0, which adds nothing; the core writes the fingerprint.

Up to 0.9, this module added to the audit line what the call did: the token id (``jti``), the
SHA-256 of the statement sent to Trino for the caller, the tables it names, the rows returned
and whether they were cut, and the tables whose catalogue description reached the caller.
Since 0.10.0 the core's line carries these fields itself, by default (see
`akko_mcp_trino.audit`). The name stays accepted in ``MCP_EXTENSIONS`` so that no
configuration breaks: loaded, the module changes nothing, and ``--check`` says so.

``FINGERPRINT_FIELDS``, ``FingerprintEvent`` and ``FingerprintAudit`` stay for the code that
imports them: the core's fields, the core's event, and a sink that hands each event on as it
is.
"""

from typing import Any, Mapping

from ..audit import CORE_FIELDS, AuditEvent
from ..config import Config
from ..extensions import Extension

# The fields of the line an extension's field may never take: the core's, fingerprint included.
FINGERPRINT_FIELDS = CORE_FIELDS
# The event of a tool call: the core's, which carries the fingerprint since 0.10.0.
FingerprintEvent = AuditEvent


class FingerprintAudit:
    """A sink that hands each event to ``inner`` as it is: the core's line already carries
    the fingerprint."""

    def __init__(self, inner: Any) -> None:
        """Write through ``inner``."""
        self.inner = inner

    def record(self, event: AuditEvent) -> None:
        """Record the event through the wrapped sink, unchanged."""
        self.inner.record(event)


class FingerprintAuditExtension(Extension):
    """The name of 0.9, kept: the core writes the fingerprint, the module adds nothing."""

    name = "fingerprint-audit"

    def check_lines(self) -> list[str]:
        """Say that the module is an alias and does nothing."""
        return [
            "fingerprint-audit: an alias since 0.10.0, it adds nothing: the core's audit line "
            "carries token_id, sql_sha256, tables, rows, truncated and metadata_served"
        ]


def create(config: Config, env: Mapping[str, str]) -> FingerprintAuditExtension:
    """The module; it reads no setting of its own."""
    return FingerprintAuditExtension()
