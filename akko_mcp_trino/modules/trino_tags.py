"""trino-tags: an alias since 0.10.0, which adds nothing.

Every query of a call carries the tags ``request_id=<id>`` and ``tool=<tool>`` from the core
(`akko_mcp_trino.trino_call`, ``TRINO_CLIENT_TAGS``, on by default), with the trace token and
the client info. The name stays accepted in ``MCP_EXTENSIONS`` so that no configuration
breaks; ``--check`` says it is an alias.
"""

from typing import Mapping

from ..config import Config
from ..extensions import Extension


class TrinoTagsExtension(Extension):
    """The alias: no tag of its own, the core sends them."""

    name = "trino-tags"

    def check_lines(self) -> list[str]:
        """That the module is an alias."""
        return [
            "trino-tags: an alias since 0.10.0, it adds nothing: the core tags every query "
            "with request_id=<id> and tool=<tool> (TRINO_CLIENT_TAGS)"
        ]


def create(config: Config, env: Mapping[str, str]) -> TrinoTagsExtension:
    """The module; it reads no setting of its own."""
    return TrinoTagsExtension()
