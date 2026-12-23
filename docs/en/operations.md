# Operations

**English** · [Français](../fr/operations.md)

## Scaling and resource groups

The aggregate query of [`profile_table`](tools.md#profile_table) carries the client tag
`MCP_PROFILE_CLIENT_TAG` (`mcp-profile` by default). Trino's resource groups can therefore limit
how many of these queries run at once and the memory they take. Here is an example for the
file-based resource group manager. The figures are a starting point, not a measurement. Every
selector names a leaf group, so queries without the tag need their own group (`global.other`
here); otherwise Trino rejects them:

```json
{
  "rootGroups": [
    {
      "name": "global",
      "softMemoryLimit": "80%",
      "hardConcurrencyLimit": 100,
      "maxQueued": 1000,
      "subGroups": [
        {"name": "profile", "softMemoryLimit": "10%", "hardConcurrencyLimit": 2, "maxQueued": 20},
        {"name": "other", "softMemoryLimit": "70%", "hardConcurrencyLimit": 98, "maxQueued": 980}
      ]
    }
  ],
  "selectors": [
    {"clientTags": ["mcp-profile"], "group": "global.profile"},
    {"group": "global.other"}
  ]
}
```

The resource group limits Trino, and `MCP_PROFILE_MAX_CONCURRENT` (4) limits each replica of this
server. A profile waiting in a Trino queue still holds one of the replica's
`MCP_MAX_CONCURRENT_CALLS` slots. So past that many profiles at once, a call immediately returns
`"kind": "busy"` and sends no query. Keep it at or below the group's `hardConcurrencyLimit` plus
`maxQueued`, divided by the number of replicas.

Each replica runs at most `MCP_MAX_CONCURRENT_CALLS` tool calls at once (32 by default); past
them, a call is refused `busy` at once instead of waiting in a queue of the pod. Measured on one
replica with one CPU, the server answers about 375 calls a second that need no Trino and spends
about 10 ms of CPU on a call that does: the bound is reached when calls wait on Trino, not when
the server works. Size it from Trino, not from the pod:

- keep `MCP_MAX_CONCURRENT_CALLS` times the number of replicas at or below the
  `hardConcurrencyLimit` plus `maxQueued` of the group that holds the server's `TRINO_SOURCE`, so
  that the queue is in Trino, visible and bounded, rather than in the pods;
- take at least `peak calls at once / MCP_MAX_CONCURRENT_CALLS` replicas, and watch
  `mcp_trino_tool_calls_in_flight` and `mcp_trino_request_refusals_total{reason="busy"}`.

One caller runs at most `MCP_MAX_CONCURRENT_CALLS_PER_CALLER` calls at once on a replica (4 by
default, `limits.maxConcurrentCallsPerCaller` in the chart), so that an agent that runs long
statements side by side cannot have everyone else refused `busy`. Keep it at a quarter of
`MCP_MAX_CONCURRENT_CALLS` or less. Past it, only that caller is refused, with `"kind": "busy"`
and `retry_after_seconds`; the audit and the metric give the reason `caller_busy`. Each replica
counts the calls it runs: with N replicas, a caller may run N times as many. Calls without a
verified caller count as one caller (`TRINO_USER` in `service` mode): if every user reaches the
server under one technical account, or the door is off, that account is one caller, and the
setting must be `0` or sized for all of them.

A call keeps its slot until its thread ends, even when it has already answered its
`time_budget` error: on a Trino that never answers, the slots fill up and new calls are refused
`busy` rather than piling up threads. The budget counts from the call's arrival, and a query
waits for Trino no longer than its budget (`TRINO_REQUEST_TIMEOUT_SECONDS`), so the slots free
themselves within the budget.

Each call of `search_columns` runs up to `MCP_SEARCH_CONCURRENCY` metadata statements at once in
Trino. Limit them with a resource group on the server's `TRINO_SOURCE`, as for the client tag of
`profile_table`, or set `MCP_SEARCH_CONCURRENCY=1` to read one catalog at a time. The core tags every query with its tool
(`TRINO_CLIENT_TAGS`, see [What Trino receives](#what-trino-receives)), so that a resource group
can target the queries the agents write themselves.

## Refusals

Every refusal carries `X-Reason` and the request id, never the token. The core refuses with
`401 unauthenticated` a request without a valid token (none, forged, expired, or issued for
another audience, Trino's included), and says in the body what to send:

```json
{"error": "unauthenticated", "message": "this server requires a bearer token issued for it by the identity provider: send Authorization: Bearer <access token>"}
```

When `MCP_RESOURCE_URL` is set, the server publishes its protected resource metadata at
`/.well-known/oauth-protected-resource`, and under the path of the URL, such as
`/.well-known/oauth-protected-resource/mcp`. The metadata names the resource and
`MCP_OIDC_ISSUER` as its authorization server, and the `401` carries
`WWW-Authenticate: Bearer resource_metadata="…"`, as the MCP authorization specification asks. An
extension's guards add their own reasons, and its documents and challenges take precedence over
the core's.

## Warnings

A configuration that leaves something open is reported in three places: a `WARNING` line at
start, `--check`, and the `instructions` of the MCP initialization, sent to every host. The core
warns in these cases, with this text:

| Condition | Warning |
|---|---|
| `TRINO_IDENTITY_MODE=service` | `TRINO_IDENTITY_MODE=service: every query runs as the Trino user '<TRINO_USER>', whoever calls; Trino cannot tell callers apart` |
| `MCP_AUTH_ENABLED=false` | `MCP_AUTH_ENABLED=false: no caller is verified; anyone who reaches this server queries Trino` |
| `MCP_AUTH_REQUIRED=false`, with authentication enabled | `MCP_AUTH_REQUIRED=false: a request without a valid token is served too` |
| `TRINO_VERIFY=false` (or `0`, `no`) over https | `TRINO_VERIFY=false: Trino's certificate is not verified, so the server cannot know whom it sends its credentials to; set TRINO_VERIFY=true, or the path of a CA bundle` |
| `MCP_JWKS_URL` not https, with token verification on | `MCP_JWKS_URL=<url>: the keys that verify tokens are read over plain http, so anyone on the path could substitute them and mint accepted tokens; set an https MCP_JWKS_URL` |
| `TRINO_TOKEN_EXCHANGE_VERIFY=false` (or `0`, `no`) in `jwt` mode | `TRINO_TOKEN_EXCHANGE_VERIFY=false: the token endpoint's certificate is not verified, so the server cannot know whom it sends its client secret and the callers' tokens to; set TRINO_TOKEN_EXCHANGE_VERIFY=true, or the path of a CA bundle` |
| no `discovery` tool exposed | `MCP_TOOLSETS leaves out every discovery tool: the agent writes its queries without listing or describing the tables it may read; add discovery` |
| `MCP_SEARCH_RESERVE_SECONDS=0` with a call budget | `MCP_SEARCH_RESERVE_SECONDS=0: a search of search_columns may run to the end of the call's budget, and the call then answers its time_budget error with nothing it found` |
| `MCP_CALL_TIMEOUT_SECONDS=0` | `MCP_CALL_TIMEOUT_SECONDS=0: a tool call has no time budget, so search_columns refuses to search every catalog and searches a named catalog only` |
| `MCP_EXTRA_READ_COMMANDS` names commands | the warning names the commands it enables; [Security](security.md#the-statements-an-agent-may-send) says what they are |
| `MCP_DESCRIBE_MAX_COLUMNS` above `MCP_PROFILE_DESCRIBE_ROWS` | `MCP_DESCRIBE_MAX_COLUMNS=<n> is above MCP_PROFILE_DESCRIBE_ROWS=<n>: describe_table shows columns profile_table cannot name` |
| `full` in `MCP_PROFILE_MODES` with no time budget | `MCP_PROFILE_MODES allows full while MCP_PROFILE_TIMEOUT_SECONDS, TRINO_QUERY_TIMEOUT_SECONDS and MCP_CALL_TIMEOUT_SECONDS are 0: a full profile reads every row it may read with no time limit` |
| a context provider without `MCP_CONTEXT_CANARY` | `MCP_CONTEXT_CANARY is not set: nothing checks that Trino filters its listings, and context follows what Trino lists` |
| a context provider in `service` mode | `context visibility is the service account's` |

## Audit and logs

The server writes two kinds of line to stderr: the audit, on the `mcp.audit` logger, and the
technical log of its other loggers. Over stdio, stderr is what the host keeps; in a pod, it is
what the cluster's collector reads. The server sends no line anywhere itself: shipping, keeping
and protecting them is the job of the platform (see [Sending the lines to a SIEM](#sending-the-lines-to-a-siem)).

### Log format

`MCP_LOG_FORMAT` chooses the format of every line.

- `text`, the default in 0.8, keeps the lines of earlier versions: `LEVEL:logger:message`. The
  audit line is the message of `mcp.audit`, so it comes out as `INFO:mcp.audit:{...}`.
- `json` writes every line as one JSON object, with nothing before it: `ts` (UTC, ISO 8601 with
  milliseconds), `level`, `logger`, then `msg` for a technical line, or the audit's fields at
  the top level. uvicorn's own lines take the same format. An exception that goes with a
  technical line is in `exc`, on the same line.

Every audit line carries its own `ts` in both formats, so that a line kept without its collector
still says when it was written. A later minor release may make `json` the default over HTTP;
[MIGRATING.md](../../MIGRATING.md) will say so first.

### Log levels

`MCP_LOG_LEVEL` (`INFO`) sets the level of the technical lines: `DEBUG`, `INFO`, `WARNING` or
`ERROR`. The audit does not depend on it: `mcp.audit` has a handler of its own, at `INFO`, and
does not go through the root logger, so that `WARNING` or `ERROR` never drops an audit line, and
a line is written once whatever the level. A line the server fails to write to stderr is
counted in `mcp_trino_audit_write_failures_total` and tried again (see
[When the log output breaks](#when-the-log-output-breaks)); with `seq`, a store sees both the lines lost
on the way and those never written.

No level writes a statement, a token or a value read: the server's own lines never carry them,
and the libraries that write request URLs or bodies (`httpx`, `httpcore`, `httpx2`, `httpcore2`, `urllib3`, `trino`, `sse_starlette`)
never go below `WARNING`. The MCP SDK's loggers follow `MCP_SDK_LOG_LEVEL` (`WARNING`): at `INFO`
they write each MCP session id, at `DEBUG` each request, statements included. Raise it for a
diagnosis only; `--check` says what it then writes.

### A tool call

Every tool call, a plugin's included, writes one line. Here is one, in `json`, in `jwt`
mode, from a client of the 2025-11-25 revision without a session (the default), whose SDK put
the `traceparent` of its span in the call's `_meta`, put on several lines for reading (the
server writes it on one). The fields up to `query_ids` are those
of 0.9.0, in the same order; the others came with 0.10.0 (version 2 of the line):

```json
{
  "ts": "2026-11-28T16:15:17.269Z",
  "level": "INFO",
  "logger": "mcp.audit",
  "event": "tool_call",
  "request_id": "7f3a2c19e0b84d6a9c1e5b2f8d4a6c03",
  "tool": "execute_query",
  "subject": "alice",
  "client_id": "reporting-agent",
  "mcp_client": "",
  "client_ip": "198.51.100.7",
  "identity_mode": "jwt",
  "trino_user": "alice",
  "ok": true,
  "error": "",
  "duration_ms": 136,
  "query_ids": ["20261128_161517_00302_qyb4k"],
  "protocol_version": "2025-11-25",
  "rpc_id": "2",
  "mcp_session": "",
  "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
  "parent_span_id": "00f067aa0ba902b7",
  "trace_origin": "client",
  "token_id": "jti-0001",
  "sql_sha256": "f0359bcef53a8cf104088dca1e2a2ff02ef3c9a2cbd35210117e0e02dce5b93c",
  "tables": ["tpch.tiny.nation"],
  "rows": 25,
  "truncated": false,
  "metadata_served": [],
  "audit_version": 2,
  "instance": "3c9e1f7a2b64",
  "seq": 6,
  "transport": "streamable-http",
  "server": "akko-mcp-trino"
}
```

| Field | Meaning |
|---|---|
| `ts`, `event` | when the line was written (the end of the call), and `tool_call` |
| `request_id` | the `X-Request-Id` sent by a proxy or gateway of `MCP_TRUSTED_PROXIES` in front of the server, when it is a plain identifier (letters, digits, `.`, `_`, `:`, `-`, at most 128 characters), or one the server generated (a client's own header is never read: the id goes to Trino with the call's queries); every response of the MCP endpoint echoes it. A call over stdio gets its own |
| `tool` | the tool called |
| `subject` | the verified caller, from `MCP_JWT_USER_CLAIM`; empty when no token was verified (`MCP_AUTH_ENABLED=false`, stdio without `MCP_USER_TOKEN`) |
| `client_id` | the application the token was issued to, the first of `MCP_JWT_CLIENT_CLAIMS` the token carries (`azp`, then `client_id`); verified with the token, empty without one |
| `mcp_client` | `name/version` of the MCP client as it declared itself at initialization (`clientInfo`), cut to 64 and 32 characters, printable ASCII only. Declared, never verified: any client may write any name. Use `client_id` to know which application holds the token. Empty for a client of the 2025-11-25 revision served without a session (`MCP_STATELESS_HTTP=true`, the default): it declares itself in the initialization, a request of its own, and no later request carries it; a client of the 2026-07-28 revision declares itself in every request |
| `client_ip` | the address of the client: the peer's, or behind `MCP_TRUSTED_PROXIES`, the one their `X-Forwarded-For` gives (see [The client's address](#the-clients-address)); empty over stdio |
| `identity_mode` | `TRINO_IDENTITY_MODE`: how the server reaches Trino |
| `trino_user` | the user Trino saw for the call's queries: `TRINO_USER` in `service`, the caller in `jwt` and `impersonation`, the user Trino named in `oauth2`; empty when the call ran no query |
| `ok`, `error` | the outcome; `error` is a code, never a message, because a message from Trino may quote a value read from a row (`Cannot cast '<value>' to INT`): Trino's error type and name for a Trino error (`USER_ERROR:INVALID_CAST_ARGUMENT`), the class of any other exception (`TimeoutError`, `CallTimeout` past the call's budget), the code a tool names for its own refusal (`read_only`, `invalid_argument`, `sql_too_long`, `sql_too_nested`, `parse_deadline`, `parse_no_worker`, `parse_busy`, `parse_failed`, `result_columns_too_long`) or a plugin with `note(error=...)`, else `tool_error`. The agent reads the whole message |
| `duration_ms` | how long the call took |
| `query_ids` | the ids Trino gave the call's queries, in order, a failed query's included: the key of Trino's query history (`system.runtime.queries`, `/v1/query`, the event listeners). Up to `MCP_AUDIT_MAX_NAMES`; past them, `query_ids_cut` says how many more there were |
| `protocol_version` | the MCP revision of the request, as the client declared it (`2025-11-25`, `2026-07-28`), 16 characters at most |
| `rpc_id` | the JSON-RPC id of the `tools/call` request, as the client sent it, printable ASCII, 64 characters at most: the key of the call in the client's own log, if it keeps one. Declared, never verified |
| `mcp_session` | the first 16 hexadecimal digits of the SHA-256 of the MCP session id (`Mcp-Session-Id`, or the `session_id` of an SSE message), never the id itself, which joins a request to a session; empty over stdio and over streamable HTTP without a session (`MCP_STATELESS_HTTP=true`, the 2026-07-28 revision) |
| `trace_id`, `parent_span_id`, `trace_origin` | the W3C trace the call belongs to, when the request carried a valid context: the trace id (32 hexadecimal digits), the id of the caller's span (16), and where they came from: `client` (the `traceparent` of the request's `_meta`, as MCP defines it), `edge` (the `traceparent` header a trusted proxy set, read only when the peer is in `MCP_TRUSTED_PROXIES`), or empty. Declared, never verified, like `mcp_client`: a client may reuse another trace's id, which blurs a search and opens no access. Without a valid context, the three are empty: the server makes none up, `request_id` stays the key. `tracestate` and `baggage` are never read nor written. A `traceparent` that is not valid (another version than `00`, upper case, an id of zeros) is ignored and counted in `mcp_trino_trace_context_invalid_total` |
| `token_id` | the token's `jti`, never the token; empty without a verified token |
| `sql_sha256` | the SHA-256 of the statement sent to Trino for the caller. A tool that sends several keeps the last one it noted, the one that answered the agent (the aggregate of `profile_table`, the sample of `describe_table`). Trino keeps the text, and so does a policy engine that records it: the same digest joins them |
| `tables` | the tables named in the statement, as the server parsed it, not resolved through views: a view is named, not the tables behind it. For the tables Trino really read, columns included, read Trino's event listener (`inputs_json`). `tables_cut`, right after the list, when it was cut |
| `rows`, `truncated`, `truncated_reason` | the rows or items returned; whether the answer was cut, and why (`rows` or `bytes`, only when it was) |
| `metadata_served` | the tables whose description a catalogue provider served to the caller; `metadata_served_cut` when cut |
| `audit_version` | `2` since 0.10.0 (0.9.0 wrote version 1 without saying it) |
| `instance`, `seq` | 12 hexadecimal digits drawn when the process starts, and the rank of the line in that process, from 1, every audit line counted, refusals included. A gap in `seq` within one `instance` is a line lost between the server and the store |
| `transport` | `stdio`, `streamable-http` or `sse` |
| `server` | `akko-mcp-trino`, on every line since 0.11.0: a store that keeps the trails of several MCP servers of the same audit format (akko-mcp-atlas writes its own name) tells them apart by it |
| `line_cut` | only on a line cut to its bound, see below |

The line has no field that could hold the bearer, the SQL text, the arguments of the tool or a
value read. Each list keeps `MCP_AUDIT_MAX_NAMES` names (200 by default) and counts the others,
once each, at a constant cost: a search over a thousand catalogs never writes a line without a
limit. A serialized line never exceeds 15 000 bytes, under the 16 KiB at which container runtimes
split a line: past it, the names of `metadata_served`, then `tables`, then `query_ids` are
dropped from the end and counted in their `_cut` field, and `line_cut` is `true`; a value is never
cut in two. A field an extension adds never takes the place of a field of the core: it is
dropped and counted in `extra_dropped`. [`docs/audit-schema-v2.json`](../audit-schema-v2.json) is the
JSON schema of a line, checked by the tests against the lines the server writes.

### A refused request

Every request refused before a tool runs writes one line, with `"event":"refused"`, and counts in
`mcp_trino_request_refusals_total{reason}`: at the door, and for a tool call the server's limits
refused (`busy`, `rate_limited`, see [Configuration](configuration.md#calls-at-once-and-rate-limits)).
An example line, a request without a token, the fifth line of its process:

```json
{"ts":"2026-11-28T16:15:18.547Z","level":"INFO","logger":"mcp.audit","event":"refused","request_id":"b81e4d07a2c94f5e8d3a1c6b9e0f2a47","reason":"missing_token","status":401,"client_ip":"198.51.100.7","subject":"","client_id":"","audit_version":2,"instance":"5a0d8c2e91f3","seq":5,"transport":"streamable-http","server":"akko-mcp-trino"}
```

| Field | Meaning |
|---|---|
| `ts`, `event` | when, and `refused` |
| `request_id` | as for a call; the client received it in `X-Request-Id` |
| `reason` | why, a stable code from the table below |
| `status` | the HTTP status of the answer; `0` over stdio, and for a tool call refused by the server's limits, which is answered within MCP |
| `tool` | only for a tool call refused before its tool ran: the tool asked for, as the client named it (printable, 64 characters at most, for a tool the server does not expose) |
| `mcp_client`, `identity_mode`, `protocol_version`, `rpc_id`, `mcp_session`, `trace_id`, `parent_span_id`, `trace_origin`, `token_id` | only for a tool call refused before its tool ran, after `tool`, and then always: as for a call, so that the refusal joins the client's log, its trace and its token. The schema requires them on a `refused` line that names a `tool`. Over streamable HTTP without a session (`MCP_STATELESS_HTTP=true`, the default), `mcp_session` is empty on these lines too, and so is `mcp_client` for a client of the 2025-11-25 revision, which declares itself only in its initialization: such a refusal joins its client by `request_id`, `rpc_id`, `trace_id` and `token_id`, never by session |
| `client_ip` | as for a call |
| `repeated`, `since`, `client_ips`, `client_ips_cut` | only on the line that counts refusals not written one by one (below) |
| `audit_version`, `instance`, `seq`, `transport`, `server` | as for a call: a refusal takes its number in the same sequence |
| `subject`, `client_id` | those of a token that was verified (a refusal after the token, by an extension or by the transport); empty otherwise. A token the server could not verify names nobody, and none of its claims is written |

| Reason | Status | When |
|---|---|---|
| `missing_token` | 401 | no bearer, with `MCP_AUTH_REQUIRED=true` |
| `invalid_token` | 401 | a bearer that does not parse as a JWT, or any other failure of the check |
| `bad_signature` | 401 | signed by a key of the JWKS, but the signature does not match |
| `unknown_key` | 401 | the JWKS was read, and no key of it matches the token's `kid` (or the token names none) |
| `jwks_unreachable` | 401 | the last read of the JWKS failed (no complete answer within `MCP_JWKS_TIMEOUT_SECONDS` included), and the server holds no key for the token's `kid` |
| `wrong_algorithm` | 401 | an algorithm outside `MCP_JWT_ALGORITHMS`, or not the one its key declares |
| `wrong_audience` | 401 | no audience this server accepts, or the audience of Trino's tokens (`TRINO_TOKEN_EXCHANGE_AUDIENCE`) |
| `wrong_issuer` | 401 | another issuer than `MCP_OIDC_ISSUER` |
| `token_expired`, `token_not_yet_valid` | 401 | past `exp`, or before `nbf` or `iat`, beyond `MCP_JWT_LEEWAY_SECONDS` |
| `missing_claim` | 401 | no `exp`, `iss` or `aud` |
| `no_user_claim` | 401 | no usable `MCP_JWT_USER_CLAIM` |
| an extension's reason | its own | `client_not_allowed`, `insufficient_scope` with [`token-policy`](modules.md#token-policy); a reason that is not a short lower-case word is written and counted as `extension_refused` |
| `host_not_allowed` | 421 | a `Host` outside `MCP_ALLOWED_HOSTS` |
| `origin_not_allowed` | 403 | a web page's request: an `Origin` header not in `MCP_ALLOWED_ORIGINS` |
| `payload_too_large` | 413 | a body larger than any call this server accepts (see [Security](security.md#requests-that-never-end)) |
| `request_body_timeout` | 408 | a body not received whole within `MCP_REQUEST_BODY_SECONDS` |
| `transport_refused` | any other | any other status the transport refuses with |
| `request_header_timeout` | none | a connection closed after `MCP_REQUEST_HEADER_SECONDS` without a complete request, on either port: counted only, since no request was made, it writes no audit line |
| `session_invalid` | 404 | an MCP session the server does not know (another replica's, or expired), or one that another caller opened; only with `MCP_STATELESS_HTTP=false` or `sse` |
| `not_found` | 404 | a path the server does not serve |
| `bad_request`, `method_not_allowed`, `not_acceptable`, `unsupported_media_type`, `conflict` | 400, 405, 406, 415, 409 | what the MCP transport refuses: an unreadable body, a method, an `Accept` or a `Content-Type` it does not serve. Without a session (`MCP_STATELESS_HTTP=true`), a client of a 2025 revision that asks for a stream with `GET` is answered 405 and goes on: `method_not_allowed` is then no sign of a fault |
| `busy` | 0 | a tool call past `MCP_MAX_CONCURRENT_CALLS`; the agent receives a tool error of `kind` `busy` |
| `caller_busy` | 0 | a tool call past `MCP_MAX_CONCURRENT_CALLS_PER_CALLER`, while the server has room for other callers; the agent receives a tool error of `kind` `busy` |
| `audit_unavailable` | 0 | a tool call while the audit cannot be written, with `MCP_AUDIT_REQUIRED=true` |
| `rate_limited` | 0 | a tool call past the caller's or the application's rate (`MCP_RATE_LIMIT_*`); the agent receives a tool error of `kind` `rate_limited` with `retry_after_seconds` |
| `unknown_tool` | 0 | a tool call for a tool the server does not expose; the MCP SDK answers it, and no tool runs |
| `invalid_arguments` | 0 | a tool call whose arguments the tool's signature refuses (a missing, unknown or mistyped argument), or a call the SDK refuses before any tool runs; the MCP SDK answers it |
| `cancelled` | 0 | a tool call its client cancelled before its tool ran; a call cancelled once its tool ran has its own line, `error` `cancelled`, and no other |

One reason and one verified caller write at most `MCP_AUDIT_REFUSALS_PER_MINUTE` (600) lines a
minute; the requests without a verified caller count together. The others of that minute are
counted in one `refused` line, written at its end or at the stop: `repeated` says how many,
`since` from when, `client_ips` the first 20 addresses they came from and `client_ips_cut` how
many more requests came from others; `request_id`, `client_ip` and `tool` are then empty or
absent. `seq` has no gap: a refusal counted takes no number. The metric counts every one of them.

The refusals at the door also carry `X-Reason` for the client (`unauthenticated` for the core's,
the extension's reason otherwise); the audit's `reason` is finer. A tool that refuses a statement
(`read_only`) or that Trino refuses (`USER_ERROR:PERMISSION_DENIED`) is a tool call with
`"ok":false`, not a refusal. Over stdio, a missing or invalid `MCP_USER_TOKEN` and an extension's
refusal at admission are written with `status` 0 before the server stops; in `oauth2` mode, an
admission refused on a call is written too. Requests to the health port (`/health`, `/ready`,
`/metrics`) are not audited.

### The server's start and stop

Every process opens its audit with a `server_start` line, `seq` 0, as it is about to serve, and
closes it with a `server_stop` line. Between the two come its calls and its refusals, numbered
from 1. An auditor reads in them which version and which settings served a call (same
`instance`), and a store tells a line lost from the end of a process: `last_seq` is the `seq` of
the line before the stop. Example lines, a jwt server that answered four calls and refused a
request, stopped by SIGTERM:

```json
{"ts":"2026-11-28T16:10:02.114Z","level":"INFO","logger":"mcp.audit","event":"server_start","version":"0.10.0","build":"5e2a9c41d07b3f86a1c4e9d2b70f5a3c8e61d94b","python":"3.12.16","mcp_sdk":"2.3.0","trino_client":"0.340.0","identity_mode":"jwt","auth_required":true,"audit_required":false,"trusted_proxies":0,"extensions":[],"tools":["search_columns","list_catalogs","list_schemas","list_tables","describe_schema","describe_table","profile_table","explain_query","execute_query"],"limits":{"max_rows":100,"query_timeout_s":60.0,"call_timeout_s":120.0,"max_concurrent_calls":32,"rate_limit_caller":600,"rate_limit_client":0,"max_concurrent_calls_per_caller":0},"trino":{"address":"trino:8443","catalog":"tpch","source":"trino-mcp","tls_verify":"ca","user":""},"otel":"off","config_sha256":"4d1f0b9a7c2e3856d0a4f1b7e9c25a3d6b8f0e1c4a7d9b2e5f3c6a0d8b1e4f72","audit_version":2,"instance":"e27b4c90d15a","seq":0,"transport":"streamable-http","server":"akko-mcp-trino"}
{"ts":"2026-11-28T16:20:41.903Z","level":"INFO","logger":"mcp.audit","event":"server_stop","reason":"signal","uptime_s":639.789,"calls":4,"last_seq":5,"audit_version":2,"instance":"e27b4c90d15a","seq":6,"transport":"streamable-http","server":"akko-mcp-trino"}
```

Started again with `TRINO_MAX_ROWS=7`, the next process writes `instance` `6f18a3d2c7e0`,
`limits.max_rows` 7 and another `config_sha256` (`a93e51c07d2b84f6...`).

| Field | Meaning |
|---|---|
| `version`, `build` | the package's version, and the commit the image was built from; `build` is empty outside an image, or when the build did not pass `BUILD_COMMIT` |
| `python`, `mcp_sdk`, `trino_client` | the versions of Python, of the MCP SDK and of the Trino client |
| `identity_mode`, `auth_required`, `audit_required`, `trusted_proxies` | the identity mode, whether a token is required, whether the audit is (`MCP_AUDIT_REQUIRED`, since 0.10.1), how many networks `MCP_TRUSTED_PROXIES` lists |
| `extensions`, `tools` | the extensions loaded, the tools exposed (a plugin's included) |
| `limits` | `max_rows`, `query_timeout_s`, `call_timeout_s`, `max_concurrent_calls`, the two rates per minute, `max_concurrent_calls_per_caller` (since 0.11.0) |
| `trino` | `address`, `catalog`, `source`, `tls_verify`: `system`, `ca` (a bundle the configuration names, never its path) or `off`, and `user` (since 0.11.0): `TRINO_USER`, the account the server authenticates to Trino with in `service` and `impersonation` modes, empty in `jwt` mode, where Trino authenticates each caller's own token |
| `otel` | `off` or `on`: whether the server sends its own OpenTelemetry spans (`MCP_OTEL`, see [OpenTelemetry](#opentelemetry)) |
| `config_sha256` | the SHA-256 of a canonical form of every setting of the core, sorted by name, in which every secret (`MCP_USER_TOKEN`, `TRINO_PASSWORD`, the token exchange's client secret, `MCP_CONTEXT_CANARY`) is only `set` or `unset`: changing a secret leaves it, changing a limit changes it. The settings an extension or a context provider reads on its own are not in it |
| `reason` | why the server stopped: `signal` (SIGTERM, Ctrl+C), `stdin_closed` (the host closed stdio), `error` (a start that failed, such as a port in use, or an exception) |
| `uptime_s`, `calls`, `last_seq` | seconds since the start, tool calls answered, `seq` of the line before the stop |

A process killed outright (SIGKILL, out of memory) writes no `server_stop`: a `server_start`
without one is a process that did not end by itself. The digest of the image is not known in the
container; read it from the platform (`status.containerStatuses[].imageID` on Kubernetes). An
image built from this repository's Dockerfiles says its commit only when the build passes it:
`--build-arg BUILD_COMMIT=$(git rev-parse HEAD)`; the published images do.

### The client's address

Without `MCP_TRUSTED_PROXIES`, `client_ip` is the address of the peer of the TCP connection,
whatever `X-Forwarded-For` says: a header a client wrote is never taken for an address. Behind an
ingress, a router or a gateway, set `MCP_TRUSTED_PROXIES` to their addresses, as CIDR (chart:
`server.trustedProxies`). The server then reads `X-Forwarded-For` from the right, skips the
trusted proxies, and keeps the first address that is not one; a malformed entry stops the reading
at the last trusted hop. The same rule holds for `X-Request-Id` and `traceparent`: read from a
trusted proxy only, never from a client, which could otherwise choose the id a call goes to Trino
with.

### Joining Trino's history

| Mode | Joined by |
|---|---|
| every mode | `query_ids` of the line = `query_id` in Trino's history; `trino_user` = Trino's `user`; `source` = `MCP_SERVER_NAME` or `TRINO_SOURCE` |
| every mode, since 0.10.0 | the line's `request_id` = Trino's trace token, and is in its client info and its `clientTags` (see [What Trino receives](#what-trino-receives)) |
| every mode, since 0.10.0 | `sql_sha256` = the SHA-256 of the text Trino keeps |

What Trino kept of the call above, and of a second call of the same request that Trino refused
(`/v1/query`):

```text
20261128_161517_00302_qyb4k user=alice source=trino-mcp traceToken=7f3a2c19e0b84d6a9c1e5b2f8d4a6c03 clientTags=['request_id=7f3a2c19e0b84d6a9c1e5b2f8d4a6c03', 'tool=execute_query'] FINISHED
20261128_161518_00303_qyb4k user=alice source=trino-mcp traceToken=7f3a2c19e0b84d6a9c1e5b2f8d4a6c03 clientTags=['request_id=7f3a2c19e0b84d6a9c1e5b2f8d4a6c03', 'tool=execute_query'] FAILED PERMISSION_DENIED
```

In `service` mode, Trino sees `TRINO_USER` for every caller: the line's `subject` and `client_id`
are the only record of who called. Keep the audit lines as long as Trino's history.

### What Trino receives

Every query a call sends tells Trino which call it runs for. Trino keeps it with the query: its
event listeners (HTTP, MySQL, Kafka, OpenLineage) and `/v1/query` give it back, so that an auditor
joins Trino's history and the audit lines without matching times.

| Sent | Setting (default) | What Trino keeps |
|---|---|---|
| `X-Trino-Trace-Token`: the call's `request_id` | `TRINO_TRACE_TOKEN` (`request_id`) | `traceToken` of the query (`trace_token` in the MySQL listener's table) |
| `X-Trino-Client-Info`: a compact JSON of the call, 1 KiB at most | `TRINO_CLIENT_INFO` (`on`) | `clientInfo` (`client_info`) |
| `X-Trino-Client-Tags`: `request_id=<id>`, `tool=<tool>` | `TRINO_CLIENT_TAGS` (`on`) | `clientTags` (`client_tags_json`); the resource group selectors match them |
| `/* akko-mcp-trino request_id='<id>' tool='<tool>' */` before the statement | `TRINO_SQL_COMMENT` (`off`) | the statement's text, `query` |

The client info of a call, in `jwt` mode:

```json
{"app":"akko-mcp-trino","v":"0.10.0","request_id":"7f3a2c19e0b84d6a9c1e5b2f8d4a6c03","tool":"execute_query","mcp_client":"mcp/0.1.0","client_id":"reporting-agent","trace_id":"4bf92f3577b34da6a3ce929d0e0e4736"}
```

An empty field is left out. `subject` comes last, in `service` mode only: there Trino sees
`TRINO_USER` for every caller, and the client info is the only place in Trino's history that
names who called; in the other modes Trino's `user` is the caller already. Past 1 KiB, the declared
fields are dropped first (`mcp_client`, `trace_id`, `client_id`, `tool`, `v`): `app`, `request_id`
and `subject` always stay. Each value is bounded and printable; `mcp_client` is what the MCP client
declared, never verified, as in the audit line.

The comment is for an audit that keeps the statement and nothing else, such as a policy
engine's. It changes the text Trino keeps, so `sql_sha256` is then the digest of the commented
text. Off by default.

These values are sent by the server, never taken from the client's request, but Trino does not
authenticate them: anyone who connects to Trino directly may send the same headers. The query id
in the audit line (`query_ids`) stays the join that proves which query a call sent; the trace
token and the tags find the queries of a call, and the queries sent outside the server.

Turned off, each setting restores the queries of 0.9.0: `TRINO_TRACE_TOKEN=off`,
`TRINO_CLIENT_INFO=off`, `TRINO_CLIENT_TAGS=off`. The tags of the filter by Trino's rights
(`mcp-gate`) and of `profile_table` (`mcp-profile`) are sent either way.

#### With a Ranger plugin in Trino

A Ranger plugin audits Trino's access decisions, not the queries: what an auditor finds of a call
depends on the plugin. Here is what each one records for an `execute_query` call in `jwt` mode,
with `TRINO_SQL_COMMENT=on`:

| Plugin | What its audit keeps of the call | How to join it to the audit line |
|---|---|---|
| Trino's own (`access-control.name=ranger`, Trino 466 and later) | `reqUser` (the caller), `resource` and `action` of each decision, `evtTime`; on the data decisions, `reqData` (the statement as Trino received it, comment included), `cliType` (the Trino client) and `cliIP` (the server's address); a record of the query itself, `resType` `queryid`, whose `resource` is Trino's query id | the `queryid` record's `resource` = a value of `query_ids`; the comment in `reqData` = `request_id` and `tool` |
| Apache Ranger 2.4's (`plugin-trino`) | `reqUser`, `resource`, `action`, `result`, `policy` and `evtTime` of each decision; no statement, no client, no query id | `reqUser` = `trino_user`, and `evtTime` within the call (`ts` minus `duration_ms`); then Trino's history (trace token, client tags) gives the `request_id` |

A data decision of Trino's own plugin, for such a call:

```json
{"repoType":203,"repo":"trino","reqUser":"alice","evtTime":"2026-11-28 16:15:17.000","access":"SelectFromColumns","resource":"tpch/tiny/nation/name","resType":"column","action":"select","result":1,"agent":"trino","policy":1,"enforcer":"ranger-acl","cliType":"Trino Python Client/0.340.0","cliIP":"198.51.100.20","reqData":"/* akko-mcp-trino request_id='7f3a2c19e0b84d6a9c1e5b2f8d4a6c03' tool='execute_query' */ SELECT name FROM tpch.tiny.nation ORDER BY 1","logType":"RangerAudit"}
```

With Apache Ranger 2.4's plugin, the same decision has `reqUser`, `resource`, `resType`,
`action`, `result`, `policy` and `evtTime`, and nothing else of the call: the comment changes
nothing there, and the join goes through the user and the time. In `service` mode, `reqUser` is
`TRINO_USER` for every caller with either plugin: Trino's history (client info, `subject`) and the
audit line say who called.

### Sending the lines to a SIEM

- The [audit guide](audit.md) maps the lines to ECS, OCSF and OpenTelemetry, with a Vector and
  an OpenTelemetry Collector example, and joins a call to Trino's history and Ranger's audit.
- Set `MCP_LOG_FORMAT=json`: each line is one JSON object, which a collector (Fluent Bit,
  Vector, the OpenTelemetry Collector, the platform's) reads without a parser. Route the
  `mcp.audit` logger, or the lines that have an `event` field, to the audit index.
- `ts` is the server's clock, in UTC. Synchronize the nodes with a documented reference source
  (NTP): an audit trail is only as good as its clock.
- The integrity of the lines (write once, signed or hashed storage) and how long they are kept
  are the platform's, according to the organization's policy: the server writes to stderr and
  keeps nothing. A collector that loses lines loses them silently; watch its own metrics.
- Alert on the rate of `mcp_trino_request_refusals_total` by reason: a burst of
  `bad_signature` or `wrong_audience` is a token forged or used against the wrong server, a
  burst of `client_not_allowed` an application that should not call.
- These lines answer what the texts ask of an audit trail: who, when, from where, what, with
  which outcome, and the failed access attempts. Regulation (EU) 2022/2554 (DORA), through
  Commission Delegated Regulation (EU) 2024/1774, article 12, asks for logged events, logical
  access and identities, and a clock synchronized on a documented reference
  ([EUR-Lex](https://eur-lex.europa.eu/eli/reg_del/2024/1774/oj)); the OWASP
  [MCP Security Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/MCP_Security_Cheat_Sheet.html)
  and the OWASP [MCP Top 10](https://owasp.org/www-project-mcp-top-10/) (MCP08, lack of audit and
  telemetry) ask to log each tool call with its user and its time. Compliance is the deployment's,
  not a component's.

### Profiles

| Setting | Test (a workstation, stdio, `service`) | Production (HTTP, the chart) |
|---|---|---|
| `MCP_LOG_FORMAT` | `text`, stderr kept by the host | `json`, read by the cluster's collector |
| `MCP_EXTENSIONS` | none (the core tags every query) | `token-policy` when the identity provider gives scopes |
| `MCP_TRUSTED_PROXIES` | none | the ingress controller or the router; the edge sets `X-Request-Id`, read from them only |
| identity | `service`, announced at start | `jwt` or `impersonation`, the door strict; `service` only for a named technical account |
| health port | none (stdio) | `networkPolicy.enabled: true`, `/metrics` open to Prometheus only |
| OpenTelemetry | `MCP_OTEL=off` | `off`, or `on` with the `otel` extra and the platform's collector (see [OpenTelemetry](#opentelemetry)) |

In the chart, the production profile reads:

```yaml
server:
  logFormat: json
  extensions: [token-policy]
  trustedProxies: ["10.128.0.0/14"]   # the router's or the ingress controller's pods
networkPolicy:
  enabled: true
```

### Telemetry

The server sends nothing to its publisher nor to any third party: it talks to Trino, to the
identity provider (JWKS, token exchange) and to the context providers it is configured with, and,
with `MCP_OTEL=on` only, to the OpenTelemetry exporter its operator sets. Nothing else.

### OpenTelemetry

`MCP_OTEL` decides whether the server sends spans. It is `off` by default.

- **`off`**: no span leaves the server. The MCP SDK wraps every message in a span of its own,
  whose status carries the message of an unexpected exception: the server removes it, so that
  nothing is sent even where the platform installs and configures an OpenTelemetry SDK. The
  audit line still reads the client's trace context (`trace_id`, `parent_span_id`, see
  [A tool call](#a-tool-call)). An auto-instrumentation agent that the platform adds instruments
  the libraries on its own, the HTTP client that talks to Trino included: that is its choice,
  not the server's.
- **`on`**: the server sends its own spans. It needs the `otel` extra
  (`pip install 'akko-mcp-trino[otel]'`: the OpenTelemetry SDK and its OTLP/HTTP exporter, no
  gRPC). The published image does not carry it: build an image of your own on top of it that
  installs the extra. Without it, the server refuses to start and `--check` says why. The
  standard variables set the exporter and the sampling: `OTEL_EXPORTER_OTLP_ENDPOINT` (or
  `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`), `OTEL_EXPORTER_OTLP_HEADERS`, `OTEL_SERVICE_NAME`
  (`akko-mcp-trino` by default), `OTEL_RESOURCE_ATTRIBUTES`, `OTEL_TRACES_SAMPLER` and
  `OTEL_TRACES_SAMPLER_ARG`. When the platform has already installed an SDK tracer provider, the
  server uses it. The spans leave in batches, from a bounded queue, and the last ones are sent
  when the server stops.

The spans, with `on`:

| Span | Kind | Attributes |
|---|---|---|
| `{mcp.method.name} {tool}` for a tool call (`tools/call execute_query`), `{mcp.method.name}` otherwise | `SERVER` | `mcp.method.name`, `mcp.protocol.version`, `jsonrpc.request.id`, `gen_ai.operation.name` (`execute_tool`), `gen_ai.tool.name`, `network.transport` (`tcp`, or `pipe` over stdio), `mcp.session.id` (the first 16 hexadecimal digits of the SHA-256 of the session id, as in the audit, never the id), `akko.mcp_trino.request_id`, `akko.mcp_trino.identity_mode`; on a failure, `error.type` (the audit's error code) and, for a JSON-RPC error, `rpc.response.status_code` |
| `{db.operation.name} {db.collection.name}` when the statement names one table (`SELECT tpch.tiny.nation`), `{db.operation.name}` otherwise | `CLIENT`, one for each Trino query of a tool call | `db.system.name` (`trino`), `db.namespace` (the catalog), `db.operation.name`, `db.collection.name`, `server.address`, `server.port`, `db.response.returned_rows`, `trino.query_id` (the name Trino gives its own spans), and on a failure `error.type`, the name of Trino's error (`PERMISSION_DENIED`) |

The SERVER span's parent is the trace the request belongs to: the client's `traceparent` in
`_meta`, or the header of a trusted proxy, as the audit reads it. With a sampler that follows
the parent (`parentbased_*`), a request that carries a trace context is sampled. The CLIENT span
sends Trino a `traceparent` of its own, the server's, never the client's: a Trino that traces
(`tracing.enabled=true`) to the same collector puts its `query` span under it, and the trace
reads from the agent to the query. The client's `tracestate` and `baggage` are never sent.

A span never carries a message: its status is `ERROR` without a description, and no exception
event is recorded. It never carries the SQL (`db.query.text`), the arguments or the result of a
tool (`gen_ai.tool.call.arguments`, `gen_ai.tool.call.result`), the subject, the client id or the
client's address: a trace backend is rarely kept like a SIEM. `akko.mcp_trino.request_id` joins
a span to the audit line, which has them. No metric goes through OpenTelemetry: Prometheus reads
`/metrics`, and an OpenTelemetry Collector can scrape it.

`OTEL_PYTHON_TRACER_PROVIDER` naming a provider that no installed package provides (a platform
that sets the OpenTelemetry variables on every pod) would stop the MCP SDK at its first import.
The server drops that variable before, says so at start and in `--check`, and goes on.

### When the log output breaks

The server writes its lines to stderr and keeps none: where they go, and for how long, is the
platform's. A pod's own log is short-lived: the kubelet rotates it by size (10 MiB, five files by
default) and it goes with the pod. Without a collector there is no durable audit.

stderr is a pipe that the container runtime, or the host over stdio, reads. When it is no longer
read (a node whose disk is full, a runtime that stalls), the pipe fills. One thread of the server
writes every line, so no call ever waits for it:

| What happens | `MCP_AUDIT_REQUIRED=false` (the default) | `MCP_AUDIT_REQUIRED=true` |
|---|---|---|
| nobody reads stderr | the calls are served; up to 8 MiB of lines wait, written in order once stderr is read again | within 5 seconds, every call is refused `audit_unavailable`, nothing reaches Trino, `/ready` answers 503 |
| a write fails (disk full, stderr closed) | the same; the line is tried again every second | the same, at once |
| more than 8 MiB wait | the next lines are lost, counted in `mcp_trino_audit_lines_dropped_total`, and their `seq` is missing | no call runs, so none is lost |
| stderr works again | nothing to do | the calls are served again, with no restart |

`/health` stays 200 in both cases: restarting the pod would not make its log read. With
`true`, what is guaranteed is that the line of an answer was handed to the platform; that the
collector kept it is the collector's to guarantee. The line of an answer withheld is written
once it can be, and says that the call ran. Alert on `mcp_trino_audit_stalled`, 1 while the audit
cannot be written.

## Health and metrics

These endpoints exist over the HTTP transports only, on the health port.

- `/health` says whether the server still answers: it watches the event loop that serves the
  tools, and answers `503` with `{"status": "error", "reason": "stalled"}` once that loop has not
  run for 30 seconds, so that Kubernetes restarts a pod that would answer nobody.
- `/health` never touches Trino, so a liveness probe cannot kill the server because Trino is slow.
  Nothing `/ready` does blocks it: the readiness probe runs in a thread of its own, one at a
  time, waited for `MCP_READY_TIMEOUT_SECONDS` (3) at most, and a failure is kept
  `MCP_READY_CACHE_SECONDS` (5), a success `MCP_READY_KEEP_SECONDS` (60). A Trino that accepts connections and never answers makes the
  pods not ready (`trino_timeout`), never restarted.
- What `/ready` checks depends on the identity mode: in `jwt` mode, Trino's public `/v1/info`; in
  `impersonation` and `service` modes, a bounded `SELECT 1` as `TRINO_USER`, impersonating no
  one. The probe's queries are not counted in `mcp_trino_queries_total`, nor in its siblings.
  When the check fails, `/ready` returns `503` with `{"status": "error", "reason": "<code>"}`,
  never the exception, whose text names the address of Trino: `trino_starting`,
  `trino_unavailable` (an HTTP 502, 503 or 504, or `/v1/info` not answering 200),
  `trino_auth_failed`, `trino_permission_denied`, `trino_query_failed`, `trino_http_error`,
  `trino_tls_failed`, `trino_timeout`, `trino_unreachable` (a name that does not resolve, a
  connection refused), `identity_refused` or `trino_error`; and `audit_unavailable`, with
  `MCP_AUDIT_REQUIRED=true`, while the audit cannot be written. The exception goes to the server's
  log once each time the reason changes, and so does the return to ready:

  ```json
  {"ts":"2026-11-28T16:15:19.126Z","level":"WARNING","logger":"akko_mcp_trino.health","msg":"not ready: trino_unreachable (TrinoConnectionError: failed to execute: HTTPConnectionPool(host='trino-absent', port=8080): Max retries exceeded with url: /v1/statement (Caused by NameResolutionError(\"HTTPConnection(host='trino-absent', port=8080): Failed to resolve 'trino-absent' ([Errno -2] Name or service not known)\")))"}
  ```
- `/metrics` exposes `mcp_trino_queries_total`, `mcp_trino_query_errors_total`,
  `mcp_trino_query_duration_seconds` and `mcp_trino_sql_refusals_total`, the statements refused
  before Trino by `reason`: `too_long`, `too_nested`, `caller_busy`, `no_worker`, `deadline` (a
  parse cut by the deadline) or `worker_failed`; never a statement or a name. It also exposes
  `mcp_trino_request_refusals_total`, the requests refused before any tool ran, by the `reason`
  of their [audit line](#a-refused-request) (`busy`, `caller_busy` and `rate_limited` included),
  `mcp_trino_tool_calls_in_flight`, the tool calls running in the process,
  `mcp_trino_trace_context_invalid_total`, the `traceparent` values ignored as not valid (in a
  request's `_meta`, or in the header of a trusted proxy, counted once per HTTP request that
  carries it), and `mcp_trino_ready_checks_total`, the readiness probes, by `result` (`ready` or the code of the
  reason). With context providers loaded, it also exposes, by provider,
  `mcp_trino_context_calls_total`, `mcp_trino_context_errors_total` (by status),
  `mcp_trino_context_call_duration_seconds`, `mcp_trino_context_cache_lookups_total` (hit or
  miss), `mcp_trino_context_cache_bytes` and `mcp_trino_context_breaker_open`. A call the tool
  stops waiting for is counted as one that ended, each source read as `partial` or
  `unavailable`; a server stopping during a read counts a few such calls. With token
  verification on, it exposes `mcp_trino_jwks_fetches_total` (by `result`, `ok` or `failed`) and
  `mcp_trino_jwks_up`, 0 after a failed read of the JWKS
  ([Security](security.md#authentication)).
- `/metrics` also counts the tool calls, from their audit lines:
  `mcp_trino_tool_calls_total` by `tool` and `outcome` (`ok`, `error`, `timeout` for a call past
  its budget, `cancelled` by its client, `refused` by the server's limits),
  `mcp_trino_tool_call_duration_seconds` by `tool` (buckets from 0.01 to 300 s, those the
  OpenTelemetry conventions for MCP advise) and `mcp_trino_tool_call_rows` by `tool` (1, 10, 100,
  1 000, 10 000). `tool` is a tool the server exposed at start, a plugin's included, or `other`.
  `mcp_trino_audit_lines_total` counts the audit lines by `event` (`tool_call`, `refused`,
  `server_start`, `server_stop`), `mcp_trino_audit_write_failures_total` those whose first
  write failed, `mcp_trino_audit_lines_dropped_total` those lost, `mcp_trino_audit_stalled` is 1
  while the audit cannot be written, and `mcp_trino_build_info` is 1 with the `version`, `identity_mode` and `transport`
  of the process. No label names a caller, an application, a table or an error of Trino: per
  caller, read the audit lines in the SIEM.

## Upgrading

[MIGRATING.md](../../MIGRATING.md) gives every step. In short:

**From 0.7 to 0.8.** [MIGRATING.md](../../MIGRATING.md#from-07-to-08) lists the changes, among them
the modules that `MCP_EXTENSIONS` now names one by one.

**From 0.7.0.** 0.7.1 and 0.7.2 are security releases. `execute_query` refuses `SHOW STATS`,
`EXPLAIN`, `SHOW CREATE` and the other reads listed in
[Security](security.md#the-statements-an-agent-may-send), and the user is read from `sub`. With
Keycloak, set `MCP_JWT_USER_CLAIM=preferred_username` before upgrading.

**From 0.6.** 0.7.0 removes and renames nothing: it adds `search_columns` and `describe_schema`,
pages the listings, and gives every error a `kind`. Let the engine's policy read `system.jdbc` and
`system.metadata`, which the two new tools read (0.6 advised refusing all of `system`). Keep
`MCP_CALL_TIMEOUT_SECONDS` at 0 or above `MCP_SEARCH_RESERVE_SECONDS` (2 by default), or the
server refuses to start. A `truncated` listing is no longer the end: read on with `next_offset`.
For extension authors, one helper changes its signature, and in `oauth2` mode the guards run on
every request that is not discovery, no longer once at start.

**From 0.5.** 0.6.0 changed the defaults: a verified caller is required, and the `jwt` mode
exchanges the caller's token instead of passing it on.
