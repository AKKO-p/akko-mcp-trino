# Modules

**English** · [Français](../fr/modules.md)

The core ships three modules: `token-policy`, `fingerprint-audit` and `trino-tags`. Each is off
until `MCP_EXTENSIONS` names it (comma-separated). Since 0.10.0, `fingerprint-audit` and `trino-tags`
are aliases that add nothing: the core writes the fields of the one and sends the tags of the
other. In code, a module is an extension
(`akko_mcp_trino.extensions.Extension`), loaded like any other.

The order in `MCP_EXTENSIONS` matters when two modules or extensions touch the same thing:

- if two publish a document at the same path, the last one wins;
- for a refusal, the first one that returns a challenge wins;
- audit wrappers are applied in that order.

## token-policy

A verified token must also name an allowed client and carry the required scopes. The client is
the first of `MCP_JWT_CLIENT_CLAIMS` that the token carries, and its scopes the first of
`MCP_JWT_SCOPE_CLAIMS`. Both are compared exactly, case included, with no wildcard.

- A client that is not allowed gets the 401 of an invalid token (`X-Reason: client_not_allowed`).
  It is never told which scope would let it in, since the client is checked first.
- A token without every required scope gets a 403 `insufficient_scope`. Its `WWW-Authenticate`
  names the scopes to ask for (RFC 6750 §3.1), and the protected resource metadata adds
  `scopes_supported`.
- A request without a verified token, which the core lets through when `MCP_AUTH_REQUIRED=false`,
  gets the core's 401 and challenge, never a 403.

Every client and scope must be an OAuth scope-token (printable ASCII, no space, no quote, no
backslash); otherwise the server refuses to start. It also refuses to start when neither list is
set, since the module would enforce nothing. The presence of a claim is what counts: the first
one the token carries is read, whatever it holds, so an empty `scp` never falls back to `scope`.
List only claims that the identity provider sets itself. Never list a claim that is filled from an
attribute the user can edit.

For example, the integration suite (`integration/compose.yaml`, server `mcp-scoped`) sets:

```sh
MCP_EXTENSIONS=token-policy
MCP_ALLOWED_CLIENTS=mcp-host
MCP_REQUIRED_SCOPES=data:query
```

A token of the client `mcp-host` without the scope `data:query` gets this answer:

```http
HTTP/1.1 403 Forbidden
X-Reason: insufficient_scope
WWW-Authenticate: Bearer resource_metadata="http://mcp-scoped:3000/.well-known/oauth-protected-resource/mcp", error="insufficient_scope", scope="data:query"

{"error":"insufficient_scope","message":"the token lacks a scope this server requires: ask the identity provider for a token with the scopes the WWW-Authenticate header names"}
```

The protected resource metadata names the scope:

```json
{
  "resource": "http://mcp-scoped:3000/mcp",
  "authorization_servers": ["https://keycloak:8443/realms/integration"],
  "bearer_methods_supported": ["header"],
  "scopes_supported": ["data:query"]
}
```

Here are the claims, by identity provider:

- Keycloak: the defaults (`MCP_JWT_CLIENT_CLAIMS=azp,client_id`, `MCP_JWT_SCOPE_CLAIMS=scope`), tested by the integration suite.
- Entra ID: `MCP_JWT_SCOPE_CLAIMS=scp`; the client is in `azp` or `appid` depending on the token version, so check one of your tokens. Not tested live.
- Okta: `MCP_JWT_SCOPE_CLAIMS=scp`, `MCP_JWT_CLIENT_CLAIMS=cid`. Not tested live.

[Okta and Entra ID](identity-providers.md) gives their whole settings.

## fingerprint-audit

Since 0.10.0 this module is an alias that adds nothing. Up to 0.9.0 it added to the audit line
what the call did: `token_id`, `sql_sha256`, `tables`, `rows`, `truncated`, `metadata_served`
and `truncated_reason`. The core's line now carries these fields itself, by default, with the
same names and meanings: see [A tool call](operations.md#a-tool-call). The name stays accepted
in `MCP_EXTENSIONS`, so that no configuration breaks, and `--check` says that it does nothing:

```text
fingerprint-audit: an alias since 0.10.0, it adds nothing: the core's audit line carries token_id, sql_sha256, tables, rows, truncated and metadata_served
```

## trino-tags

Since 0.10.0 this module is an alias that adds nothing: the core tags every query of a call
itself, by default (`TRINO_CLIENT_TAGS=on`), with the same tags, and a selector on them keeps
matching. The name stays accepted in `MCP_EXTENSIONS`, and `--check` says that it does nothing:

```text
trino-tags: an alias since 0.10.0, it adds nothing: the core tags every query with request_id=<id> and tool=<tool> (TRINO_CLIENT_TAGS)
```

Every query of a call carries two client tags (`X-Trino-Client-Tags`), each only when known:
`request_id=<id>`, the request id sent by the proxy or gateway in front of the server, or made by
the server, and `tool=<tool>`. Trino keeps them with the query, so its query history, its
resource groups and a policy engine that records them see which call of the server sent it.
[What Trino receives](operations.md#what-trino-receives) lists the rest: trace token, client info
and comment.

The core keeps an incoming request id only when it is a plain identifier, and keeps a tool name
only when it is one too, else `tool=other`. No comma and no `=` can therefore add a tag
of its own. The visibility filter's tag (`mcp-gate`) and the profile's tag (`mcp-profile`) come in
addition.

Here is a resource group for the queries the agents write themselves. The figures are a starting
point, not a measurement, and every selector names a leaf group:

```json
{
  "rootGroups": [
    {
      "name": "global",
      "softMemoryLimit": "80%",
      "hardConcurrencyLimit": 100,
      "maxQueued": 1000,
      "subGroups": [
        {"name": "agents", "softMemoryLimit": "30%", "hardConcurrencyLimit": 10, "maxQueued": 100},
        {"name": "other", "softMemoryLimit": "50%", "hardConcurrencyLimit": 90, "maxQueued": 900}
      ]
    }
  ],
  "selectors": [
    {"clientTags": ["tool=execute_query"], "group": "global.agents"},
    {"group": "global.other"}
  ]
}
```

In the integration suite, an `execute_query` call sent with `X-Request-Id: req-docs-0001`
ran its query with these client tags:

```text
X-Trino-Client-Tags: request_id=req-docs-0001,tool=execute_query
```

Trino's `system.runtime.queries` shows the query in the group that the selector on
`tool=execute_query` names (`integration/trino/resource-groups.json`, with the same selectors as
above):

```text
query_id                     resource_group_id    source
20261106_173554_00003_ppe7v  [global, agents]     trino-mcp
```

## Settings

`MCP_ALLOWED_CLIENTS` and `MCP_REQUIRED_SCOPES` are in [Configuration](configuration.md#modules),
`MCP_AUDIT_MAX_NAMES` in [its audit table](configuration.md#audit), and `MCP_JWT_CLIENT_CLAIMS`
and `MCP_JWT_SCOPE_CLAIMS` in [its identity table](configuration.md#identity).
