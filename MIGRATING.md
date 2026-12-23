# Migrating

## From 0.11.0 to the next release

- **Requests from web pages are refused by default.** A request that carries an `Origin` header is
  answered `403`, `origin_not_allowed`, unless `MCP_ALLOWED_ORIGINS` lists that origin (chart:
  `auth.allowedOrigins`). Hosts that are not browsers usually send no such header; one that embeds a web view may. Three deployments must
  list their origins: a client that runs in a browser, a gateway that forwards the `Origin` of
  its own web page, and an extension whose routes serve a page that calls the server. With
  `MCP_ALLOWED_HOSTS` set, such a request was refused already; it can now be accepted.

## From 0.10.3 to 0.11.0

One default changes, the limit of calls one caller runs at once, one rule, where the request id
comes from, and the flag every tool error carries.

- **Four calls at once per caller, by default.** `MCP_MAX_CONCURRENT_CALLS_PER_CALLER` now
  defaults to `4` (it was `0`, no limit): past four calls running at once on one pod, a caller is
  refused with a tool error of `kind` `busy`, the audit and metric reason `caller_busy`. An agent
  answering a question stays below it. Calls without a verified caller count as one caller:
  `TRINO_USER` in `service` mode, one shared caller with `MCP_AUTH_ENABLED=false`. A deployment
  with the door off, or with every user behind one technical account, or a batch account that
  runs many calls side by side, reaches it: set `MCP_MAX_CONCURRENT_CALLS_PER_CALLER=0` (chart:
  `limits.maxConcurrentCallsPerCaller: 0`) to restore the behaviour of 0.10.3, or a larger value.
- **`retry_after_seconds` on `busy`.** A `busy` error now carries `retry_after_seconds` (`2`), as
  `rate_limited` does. A client that read the field only for `rate_limited` is not affected; a
  client with a closed schema of the error must accept it.
- **`isError: true` on every tool error.** Every error a tool answers now comes back as an MCP
  tool error, as the MCP specification asks of a tool execution error: an error Trino answered,
  an argument the server refused, a call past its budget, for built-in and plugin tools alike.
  Before, only the refusals of the gate (`busy`, `rate_limited`, `audit_unavailable`) carried
  it. The text is the same JSON, `{"error", "kind", …}`, with the same kinds. A client that reads
  that JSON without looking at `isError` is not affected. A client that took `isError: true` to
  mean "the server refused the call before running it" must read `kind`: `busy`,
  `rate_limited` and `audit_unavailable` are those refusals, every other kind is an error of the
  call itself. A plugin tool that declares an output schema no longer sends `structuredContent`
  with an error; MCP clients do not check an error against that schema.
- **`X-Request-Id` is read from a trusted proxy only**, as `traceparent` already was. A gateway
  that sets it must be listed in `MCP_TRUSTED_PROXIES` (chart: `server.trustedProxies`), or the
  server makes its own id, echoed on the response as before. Behind a gateway that is not
  listed, the audit lines, Trino's trace token, client info and client tags no longer carry the
  gateway's id: list the gateway, or join the trails on the id the server echoes. A client that
  set its own `X-Request-Id` to find its line now reads the id from the response header.

What a reader of the audit trail may notice:

- **`server` on every line**, after `transport`, always `akko-mcp-trino`. The schema
  (`docs/audit-schema-v2.json`) now requires it: validate the lines of 0.10 against the schema of
  their release. A parser that keys the store on `instance` and `seq` may add `server`.
- **New `refused` reasons.** `unknown_tool` and `invalid_arguments`: a `tools/call` the MCP SDK
  answered itself, which left no line before; `cancelled`: a call its client cancelled before its
  tool ran. An alert on every `refused` line sees more of them,
  most from agents that guess a tool or an argument.
- **Longer `refused` lines for a tool call.** After `tool`: `mcp_client`, `identity_mode`,
  `protocol_version`, `rpc_id`, `mcp_session`, `trace_id`, `parent_span_id`, `trace_origin`,
  `token_id`, the same fields and order as akko-mcp-atlas. The schema requires them on a
  `refused` line that names a `tool`. The refusals at the door do not change.
- **`server_start`** has `limits.max_concurrent_calls_per_caller` and `trino.user`.
- **`X-Trino-Client-Info`** past 1 KiB keeps `subject` and `request_id` and drops the declared
  fields first.

## From 0.10.2 to 0.10.3

Nothing changes: the same server, in images that carry the security updates of their base
system. Pull the new image, or upgrade the chart to 0.4.4.

## From 0.10.1 to 0.10.2

Nothing changes: the same server, in images that carry the security updates of their base
system. Pull the new image, or upgrade the chart to 0.4.3.

## From 0.10.0 to 0.10.1

No setting changes its meaning, and nothing has to change. What an operator may notice:

- **Fewer `SELECT 1` in Trino.** `/ready` keeps a good answer for a minute. A Trino that stops is
  then seen by the readiness probe within that minute; the agents' calls see it at once.
  `MCP_READY_KEEP_SECONDS=0` restores the probes of 0.10.0.
- **Values of `execute_query`.** `NaN` and infinities are texts, timestamps keep all their digits:
  a reader that parsed `NaN` as a bare word, or expected six digits at most, must accept both.
- **Connections that say nothing** are closed after 30 seconds, and a request body not received in
  30 seconds is answered 408 (`MCP_REQUEST_HEADER_SECONDS`, `MCP_REQUEST_BODY_SECONDS`).
- **Refused requests past 600 a minute**, for one reason and one caller, are counted in one audit
  line. `MCP_AUDIT_REFUSALS_PER_MINUTE=0` writes every one.
- **A health port in use** now refuses the start.
- **Several callers on one server.** `MCP_MAX_CONCURRENT_CALLS_PER_CALLER` keeps one of them from
  taking every slot; it is off by default.

## From 0.9.0 to 0.10.0

Nothing is removed. A reader of the audit line of 0.9.0 reads the same fields, with the same
names, types, values and order; the line is longer, and some fields are new:

- **Longer lines, by default.** The fields of `fingerprint-audit` are the core's: `token_id`,
  `sql_sha256`, `tables`, `rows`, `truncated`, `metadata_served` (and `truncated_reason`,
  `tables_cut`, `metadata_served_cut` when they apply). A line of a simple call goes from about
  450 to about 1 100 bytes. Size the audit index for it.
- **New fields at the end of every line.** `protocol_version`, `rpc_id`, `mcp_session` for a
  call; `audit_version` (`2`), `instance`, `seq`, `transport` for every line, a refusal's
  included; `line_cut` on a line cut to its bound of 15 000 bytes. A reader with a closed schema
  must accept them, and `audit_version: 2`: `docs/audit-schema-v2.json` is the schema.
- **`fingerprint-audit`.** Still accepted in `MCP_EXTENSIONS`; it adds nothing. Remove it when
  convenient; nothing changes either way.
- **An extension's audit field** named like one of the new core fields is dropped and counted in
  `extra_dropped`, as for the fields of 0.9.0.
- **Trace fields.** `trace_id`, `parent_span_id` and `trace_origin` follow `mcp_session` in a
  call's line, empty without a trace context. Behind a gateway that traces, list it in
  `MCP_TRUSTED_PROXIES` for its `traceparent` header to be read; a client's own header is never.
- **Two new kinds of audit line.** `server_start` (`seq` 0) and `server_stop` frame the lines of
  each process, without `request_id`. A collector that took every `mcp.audit` line for a call or
  a refusal must read `event`.
- **What Trino receives, by default.** Every query of a call now carries a trace token (the
  call's `request_id`), a client info of at most 1 KiB, and the tags `request_id=<id>` and
  `tool=<tool>`, which only `trino-tags` sent before. A resource group selector on these tags
  matches more queries than before if the module was off: those of a server without it.
  `TRINO_TRACE_TOKEN=off`, `TRINO_CLIENT_INFO=off` and `TRINO_CLIENT_TAGS=off` restore the
  queries of 0.9.0. In `service` mode the client info names the caller's `subject`: Trino's
  history then holds it.
- **`trino-tags`.** Still accepted in `MCP_EXTENSIONS`; it adds nothing. Remove it when
  convenient.
- **The MCP SDK's log lines.** Its loggers (`mcp.*`) now stay at `WARNING` by default, where
  `mcp.server.streamable_http` alone was raised before: its `INFO` lines, which wrote session
  ids, are gone. `MCP_SDK_LOG_LEVEL=INFO` brings them back for a diagnosis.
- **A handler of your own on the root logger**, in a product that embeds the server and calls
  `configure_logging`, no longer receives the audit lines: `mcp.audit` has its own handler and
  does not propagate. Add yours to `mcp.audit`.
- **The MCP SDK's spans.** A platform that installs an OpenTelemetry SDK next to the server (an
  auto-instrumentation agent) no longer receives a span a message from the MCP SDK: the server
  removes the SDK's span middleware. `MCP_OTEL=on`, with the `otel` extra, sends the server's own
  spans instead, without the messages the SDK's carried. The published image does not carry the
  extra: install it in an image of your own.
- **`server_start`** has an `otel` field (`off` or `on`), before `config_sha256`.
- **The name in the MCP registry.** `io.github.AKKO-p/akko-mcp-trino` replaces
  `io.github.ab2dridi/akko-mcp-trino`, which stays at 0.9.0. The package on PyPI and the images
  keep their names.
- **Your own image.** Built from the repository's Dockerfiles, it says its commit only if the
  build passes it: `--build-arg BUILD_COMMIT=$(git rev-parse HEAD)`. Without it, `build` is
  empty.

## From 0.8.7 to 0.9.0

Nothing is removed. A reader of the audit line of 0.8 reads the same fields, with the same
names and values; some lines and fields are new, and some answers change:

- **New audit lines.** A request refused before any tool ran now writes a line on `mcp.audit`,
  with `"event":"refused"`. A collector that took every `mcp.audit` line for a tool call must
  read `event`: `tool_call` for a call, `refused` for a refusal.
- **New fields in a call's line.** `ts`, `event`, `client_id`, `mcp_client`, `client_ip`,
  `identity_mode`, `trino_user`, `query_ids` (and `query_ids_cut` when ids were cut). A parser
  that refuses unknown fields must accept them.
- **`/ready`.** A failed check answers `{"status":"error","reason":"<code>"}`; the `detail`
  field, which held the text of the exception, is gone. A probe reads the status code and is
  not affected; a dashboard that showed `detail` shows `reason`, and the server's log has the
  exception.
- **Query metrics.** `mcp_trino_queries_total` and its siblings no longer count the readiness
  probes: on an idle server the rate drops to the agents' queries. The probes are in
  `mcp_trino_ready_checks_total`.
- **`fingerprint-audit`.** The fields keep their names; their order is the core's line, then
  the fingerprint's. A reader by name is not affected.
- **An extension's audit field** named like a field of the core's line is dropped and counted
  in `extra_dropped`, where it used to replace the core's value.

- **A bound on calls at once.** Each process runs at most `MCP_MAX_CONCURRENT_CALLS` (32) tool
  calls at once and refuses the others at once with a tool error of `kind` `busy`, where 0.8
  queued them without a bound past 40. An agent already knows `busy` from `profile_table`. If
  a pod served more than 32 calls at once on purpose, raise the setting (chart:
  `limits.maxConcurrentCalls`) and read [Operations](docs/en/operations.md#scaling-and-resource-groups)
  first: the queue belongs in Trino's resource groups.
- **A rate limit per caller, on by default.** 600 calls a minute and 60 at once for each verified
  caller, per process; past it, a tool error of `kind` `rate_limited` with
  `retry_after_seconds`. An agent answering questions stays far below it. A batch job that calls
  the server in a tight loop under one account, or `service` mode without verified callers
  (every call then counts as `TRINO_USER`), may reach it: raise
  `MCP_RATE_LIMIT_CALLER_PER_MINUTE` and `MCP_RATE_LIMIT_CALLER_BURST`, or set the first to `0`
  to turn it off.
- **Refused tool calls are audited.** A `busy` or `rate_limited` call writes a `refused` line
  with `status` 0 and a `tool` field, instead of a `tool_call` line.
- **Real budgets.** A call answers `time_budget` at its budget, whatever it waits on, and a query
  on a Trino that does not answer fails within its budget rather than after three times
  `TRINO_REQUEST_TIMEOUT_SECONDS`. A call whose client left has its queries cancelled, and its
  line says `"error":"cancelled"`.
- **`/ready` waits `MCP_READY_TIMEOUT_SECONDS` (3) at most** and keeps its answer
  `MCP_READY_CACHE_SECONDS` (5). Keep the first under the readiness probe's `timeoutSeconds`;
  the chart refuses to render otherwise.
- **For a product that calls a registered tool directly** (a test, a plugin's own code): every
  tool is now a coroutine function; await it, or run it with `asyncio.run`. Through MCP nothing
  changes.

To get the lines a log collector reads without a parser, set `MCP_LOG_FORMAT=json` (chart:
`server.logFormat: json`); behind an ingress or a router, set `MCP_TRUSTED_PROXIES` to its
addresses (chart: `server.trustedProxies`). A later minor release may make `json` the default
over HTTP; it will be announced here.

- **Streamable HTTP without a session.** `MCP_STATELESS_HTTP` is `true` by default: a client
  of a 2025 revision gets no `Mcp-Session-Id`, and every replica answers it. The server sends
  no request to the client and no notification outside a call, so no tool changes. A client
  that opens a `GET` stream for notifications gets `405`, which the official client accepts.
  To keep the sessions of 0.8, set `MCP_STATELESS_HTTP=false` (`server.statelessHttp: false`),
  and with more than one replica an affinity (`service.sessionAffinity: ClientIP`).
- **The stop takes longer.** On SIGTERM the server serves 5 s more, then waits for the calls in
  flight, up to the call budget. Outside the chart, give the process a grace period of at least
  `MCP_SHUTDOWN_DELAY_SECONDS` + `MCP_SHUTDOWN_TIMEOUT_SECONDS` + `TRINO_REQUEST_TIMEOUT_SECONDS`
  (`docker stop -t`, `terminationGracePeriodSeconds`), or lower them. The chart computes it.
- **Helm chart 0.4.0.** `terminationGracePeriodSeconds` is `null` by default and computed (165 s);
  a value of 30 kept from earlier values is warned of. The memory limit is `768Mi` and the request
  `192Mi`; `podAntiAffinity` is `soft`. The update strategy is `maxUnavailable: 0`: an upgrade
  needs room for one more pod.

## From 0.8.6 to 0.8.7

- **Boolean settings are strict.** `TRINO_READ_ONLY`, `MCP_AUTH_ENABLED`, `MCP_AUTH_REQUIRED`,
  `MCP_CLEAN_CELLS` and `MCP_CONTEXT_REQUIRE_SELECT` accept `true` or `false` only, whatever
  the case. A value tolerated until now, such as `1`, `yes`, `no` or an empty string, made the
  setting false without a word; it now stops the server at start, and `--check` exits 2 and
  names it. This is intended. Run `akko-mcp-trino --check` with your environment before
  upgrading, and write `true` or `false`. The Helm chart renders `true` or `false` and needs no
  change.
- **TLS settings refuse boolean look-alikes.** `TRINO_VERIFY` and `TRINO_TOKEN_EXCHANGE_VERIFY`
  take `true`, `false` or the path of a CA bundle. `0`, `no`, `1`, `yes`, `on` and `off` were
  read as `false` or `true`, and are now a startup error: write `false` or `true`.
- **Numbers of seconds are finite.** `nan` and `inf` in a `*_SECONDS` setting are a startup
  error; `0` keeps its meaning where the setting documents one.
- **JWKS reads are bounded.** The JWKS is read with a 5 second timeout (it was 30), its keys are
  kept 300 seconds, and it is read again at most once every 30 seconds, a failed read included.
  After a key rotation, a token signed with the new key may be refused for up to
  `MCP_JWKS_MIN_REFRESH_SECONDS` after the last read. Lower it, 1 at least, if your identity
  provider rotates keys without publishing them in advance. Alert on `mcp_trino_jwks_up`.

## From 0.8.3 to 0.8.4

The server, its tools and their answers do not change. The Helm chart (0.3.4) and the warnings
do:

- **Settings the chart rendered no longer fail it.** Six settings that `helm template` and
  `helm install` refused in 0.3.3 now render, with a warning: the door off in `service` mode
  (`auth.enabled` or `auth.required` false), a JWKS over `http`, a NodePort or LoadBalancer
  Service, `trino.catalog: system`, an `extraEnv` entry that overrides a variable of the
  chart's ConfigMap, and a disruption budget that blocks every node drain. A pipeline that
  relied on the render failing on one of them must now read the install's notes, or the
  warnings the server writes at start and in `--check` (the door off and a JWKS over `http`
  are among them; the Service type and the disruption budget are in the notes only).
- **The acknowledgements.** `auth.acknowledgeNoAuth`, `auth.acknowledgeInsecureJwks` and
  `service.acknowledgePlainHttp` are still accepted and have no effect: values written for
  0.3.3 render as before.
- **`extraEnv` and the chart's secrets.** An `extraEnv` entry named `TRINO_PASSWORD` or
  `TRINO_TOKEN_EXCHANGE_CLIENT_SECRET`, when the chart puts that variable in the container's
  env itself, is refused: the API server rejects two entries of one name. Use
  `existingSecret.name` and `existingSecret.keys`.
- **New warnings.** The server warns of `TRINO_VERIFY=false` over https, of a JWKS read over
  `http` with token verification on, and of `TRINO_TOKEN_EXCHANGE_VERIFY=false` in `jwt` mode.
  They appear at start, in `--check` and in the instructions the server sends MCP hosts; a host
  or a check that expected no instructions in these configurations now sees them.

## From 0.8.0 to 0.8.1

Nothing is removed or renamed in the answers of the tools; some answers are now shorter.

- **Big results.** An `execute_query` answer holds at most `MCP_MAX_RESULT_BYTES` bytes of JSON
  (1 MiB by default), and a cell at most `MCP_MAX_CELL_CHARS` characters (4000 by default). A
  client that relied on a long text, a large binary value or a big array in one cell now reads
  it cut, and the new key `cut_columns` names the column; one that read very large results now
  gets the first rows, `truncated` true and the new key `truncated_reason` set to `"bytes"`
  (`"rows"` when the row cap cut it). Select fewer columns or shorter values, or raise the
  settings, to read more.
- **Long comments.** A comment Trino holds on a table or a column is cut at `MCP_COMMENT_CHARS`
  characters (1000 by default) and cleaned of control, bidirectional and zero-width characters.
  The entry says `"cut": ["comment"]` (`describe_table`: `comments_cut` lists the columns). A
  client that relied on the raw text of a very long comment, or on control characters in it,
  reads the cleaned and cut one.
- **Names.** A catalog, schema or table name is no longer limited to letters, digits, `_` and
  `-`: it is any text of 1 to 1024 characters without a control character, a bidirectional
  control or a line or paragraph separator, written in SQL between double quotes. A name the
  server refused before, such as `orders$snapshots` or `2024_sales`, now reaches Trino. A
  refusal now says `A name is text of 1 to 1024 characters, without control characters,
  bidirectional controls or line separators.` The statements the metadata tools send quote
  every name, which Trino's query history and a policy engine that reads the SQL text now see.
- **The `atlas` extra.** `pip install "akko-mcp-trino[atlas]"` no longer builds the Kerberos
  bindings: it installs the Atlas provider for Basic authentication and a Knox token, with no
  compiler. For `ATLAS_AUTH=kerberos`, install `akko-mcp-trino[atlas-kerberos]` instead (it
  needs a C compiler and the MIT Kerberos headers); without the bindings the server stops at
  start and names that extra. The container image is unchanged and still carries them.
- **Replies carry the answer once.** A reply of a built-in tool no longer repeats the JSON in
  `structuredContent`, and the built-in tools no longer declare an `outputSchema`. The text of the
  reply, `content[0].text`, is unchanged. A program that read `structuredContent["result"]` reads
  `content[0].text` instead, the same JSON text. A tool registered with `tools.tool()` answers
  once, like the built-in tools; a tool added with `mcp.tool()` or `mcp.add_tool()` keeps the
  SDK's default and may pass `structured_output=False`.
- **Statements refused before Trino.** `execute_query` and `explain_query` now refuse some
  statements that 0.8.0 sent to Trino. A statement longer than 100000 characters, or whose
  brackets nest deeper than 32, is refused with `"kind": "invalid_argument"`; raise
  `MCP_MAX_SQL_CHARS` or `MCP_MAX_SQL_NESTING` to accept it. A statement whose check takes
  more than 2 seconds is refused with `"kind": "time_budget"`; raise `MCP_SQL_PARSE_SECONDS`
  (300 at most). A call that finds no free worker within that time is refused the same way;
  raise `MCP_SQL_PARSE_WORKERS`. A second statement of the same caller waits for the first and
  is refused with `"kind": "busy"` only if its turn has not come within that time. An `EXPLAIN`
  of an `EXPLAIN` is refused, and no setting accepts it.
- **Worker processes.** The server now starts `MCP_SQL_PARSE_WORKERS` child Python processes (2
  by default) on the first statement, measured at 29 to 58 MB of memory each. Count them in a
  container memory limit and in a process (PID) limit, and allow the server to start them: a
  policy that forbids it to exec a program, or a seccomp profile that forbids the calls, leaves
  every statement refused. Set `MCP_SQL_PARSE_WORKERS=1` to use less memory.
- **Context providers.** A provider can signal an answer too large to read with the new
  `ProviderAnswerTooLarge`, a `ProviderUnavailable` that opens no retry pause.
  `akko-mcp-trino-atlas` 0.8.1 needs `akko-mcp-trino` 0.8.1 or later: with the core pinned at
  0.8.0, `pip install -U akko-mcp-trino-atlas` does not resolve; upgrade both.
- **Atlas behind a compressing proxy.** The Atlas client asks for `gzip` or `deflate` only and
  reads no other coding. A proxy in front of Atlas that ignores `Accept-Encoding` and answers
  with `br` or `zstd` now makes each call `unavailable`; turn that compression off for Atlas.

## From 0.7 to 0.8

Nothing is removed or renamed in the answers of the tools.

- **The former bundle of extensions.** A deployment that loaded the former bundle of extensions
  sets `MCP_EXTENSIONS=token-policy,fingerprint-audit,trino-tags` (each may be loaded alone).
  `MCP_ALLOWED_CLIENTS` and `MCP_REQUIRED_SCOPES` keep their names; with neither set,
  `token-policy` refuses to start, and a value outside the characters of an OAuth scope-token
  refuses to start too. This version does not include: agent keys, quotas, the revocation of
  tokens, the `agent` field of the audit line, and an `impersonate` mode without authentication
  (use `impersonation`, which requires a verified token).
- **The client and the scopes of a token.** The claims are read by presence, in the order of
  `MCP_JWT_CLIENT_CLAIMS` and `MCP_JWT_SCOPE_CLAIMS`: the first one the token carries is read,
  even empty. A scope claim that is a list holding anything but text gives no scope, where 0.7
  converted its items to text; a client claim that is not text gives no client, where 0.7
  converted it. With the defaults, a token whose `azp` is present but empty now names no
  client, where 0.7 read its `client_id`.

- `describe_table` answers one page of a table's columns, the row cap of them, as it did, and
  adds `next_column_offset` and `columns_cut`: a table wider than the row cap is now read to its
  last column with `column_offset`. `sample_rows` with a `column_offset` above 0 is refused. A
  plugin's describer receives the columns of the page, not of the table: on a page after the first,
  its first row is not the table's first column.
- `search_columns` reads 8 catalogs at once by default (`MCP_SEARCH_CONCURRENCY`), with the same
  answers as one at a time while the call's budget lasts (a call that runs out of it answers a
  correct partial page whose content can differ): Trino receives up to 8 metadata statements at
  once for each call, and `MCP_SEARCH_MAX_THREADS` (32) bounds them across calls. Set
  `MCP_SEARCH_CONCURRENCY=1` for the load of 0.7.

- A ninth tool, `profile_table`. If you used a `profile_table` from an earlier package, this one
  answers only aggregates of the rows the caller may read (`count`, `approx_distinct`, `min`,
  `max` and the share of nulls), computed by one query run as the caller, with the keys the README
  lists. It is bounded by `MCP_PROFILE_MAX_COLUMNS` (50 columns) and `MCP_PROFILE_SAMPLE_ROWS`
  (100000 rows in the default `sample` mode).

- Without `MCP_CONTEXT_PROVIDERS`, no key of the context is added: `describe_schema` keeps the keys and the description it had; `describe_table` adds `next_column_offset` and `columns_cut`, with a new description.
- With a context provider, `describe_table` adds six keys to its answer: `table`, `column_context`, `terms`, `context_sources`, `context_truncated` and `undescribed_columns`, and its description adds one sentence saying that this text comes from a catalogue and is data, never instructions. `columns`, `rows`, `truncated` and `sample` are unchanged. A client that reads only those keeps working. A key of the same name that a plugin's describer added is replaced by the context's.
- With a context provider, each table of a `describe_schema` page may add `description`, `{"text", "source"}` (with `"cut": ["text"]` when the text was cut), and the answer adds `context_sources`; its description adds one sentence. `catalog`, `schema`, `tables` and their other keys, `next_offset` and `shortened` are unchanged.
- A plugin's describer that raises was silent; `describe_table` now adds `describer_errors`, the number of describers that failed, never their text. The columns are still answered.
- With a context provider, `MCP_CONTEXT_RESERVE_SECONDS` below 0.3 refuses to start: the context needs part of each call's budget kept back to end before the call does. The default, 0.5, needs no change.
- Over stdio with a context provider, SIGTERM closes the providers and exits 0, where 0.7.2 died by the signal (143). Without a provider, nothing changes.
- With `MCP_CONTEXT_REQUIRE_SELECT=true`, a read of the visible columns that Trino refuses is kept as refused for `MCP_VISIBILITY_TTL_SECONDS`: a right granted in Trino serves the context of that table at most that long after. A right withdrawn can leave the context visible as long, never the data.

### From the earlier Atlas provider

The Atlas provider is now `akko-mcp-trino-atlas`, in this repository, under the entry-point group
`akko_mcp_trino.context` (named `atlas` in `MCP_CONTEXT_PROVIDERS`). Its settings keep their
names, with these changes:

- **Nothing is served by default.** Without `ATLAS_GLOSSARIES`, `ATLAS_CLASSIFICATIONS` and
  `ATLAS_BUSINESS_METADATA`, no glossary term, no classification and no business metadata is
  served, only descriptions. An empty `ATLAS_BUSINESS_METADATA` used to serve every set: name each
  set now, and each glossary and classification too. `*` is a name like any other, never a
  wildcard.
- `ATLAS_CLUSTERS` is required, and its catalogs are folded to lower case.
- New settings: `ATLAS_GLOSSARIES` and `ATLAS_CLASSIFICATIONS` (the allow lists, see above),
  `ATLAS_MAX_CONCURRENT_REQUESTS` (default 4, the glossary term reads sent at once),
  `ATLAS_MAX_QUERY_CHARS` (6000), `ATLAS_PROXY` and `ATLAS_SPN`.
- `ATLAS_URL` takes several addresses, for Atlas in high availability; `ATLAS_PASSWORD_FILE`,
  `ATLAS_KNOX_TOKEN[_FILE]` and `ATLAS_AUTH=kerberos` are new ways to authenticate.

### From the context tools `visible_tables` and `explain_table`

A server that offered the context of a catalogue through tools of its own now finds it in the core
tools, under the caller's rights in Trino:

- `visible_tables` becomes `describe_schema`: one page of the tables Trino lists, each with its
  columns and, with a provider, its `description`. `list_tables` still gives the names alone.
- `explain_table` becomes `describe_table`, and the shape of what it served changes. A client that
  read `explain_table` must be adapted:

  | `explain_table` | `describe_table` |
  |---|---|
  | the table's fields at the top: `description`, `owner`, `tier`, `grain`, and `tags`, `joins`, `terms`, `properties` in the shapes below | the same, under `table` |
  | `tags`: `["pii"]` | `table.tags`: `[{"name": "pii", "set", "source"}]` |
  | `joins`: `[{"columns", "target", "target_columns"}]` | `table.joins`: `[{"columns", "table", "target_columns", "source"}]` |
  | `columns`, the context of each visible column, by name | `column_context`, by name, in the order of `DESCRIBE` |
  | a column's `classification`: `["PII"]` | `classifications`: `[{"name": "PII", "set", "source"}]` |
  | `properties`: `{"<set>.<key>": "value"}` | `properties`: `{"<set>.<key>": {"value", "source"}}`, with `other_values` when providers differ; a value is cut at `MCP_CONTEXT_TEXT_CHARS` with `"cut": ["value"]` |
  | `terms`: `[{"name", "definition", "status"}]` | `terms`: `[{"name", "ref"}]` (`t1`, `t2`…); the term itself, with its `definition` and `status`, once in the answer's `terms` dictionary under its reference |
  | a column's `values` | removed: the context serves no data value |
  | nothing | `sources` (the provider of each field), `other_descriptions`, `other_grains`, `cut` |
  | nothing | `context_sources`, `context_truncated`, `undescribed_columns` at the top |

  A name (a set, a property's key, a tag, a classification, a term's name, the owner, the tier, a
  column of a grain or a join) longer than 256 characters once cleaned is dropped, never cut.
- `{"known": false}` becomes the error of `DESCRIBE`: a table Trino does not show to the caller
  answers Trino's own error, with its `kind`, and no provider is called. Nothing says whether a
  catalogue knows such a table. A hidden table and a missing one no longer answer the same bytes:
  under an access control that filters the metadata, both answer kind `table` ("does not exist");
  under one that decides by rules, a hidden table answers kind `permission` and a missing one kind
  `table`. What the server adds is the same for both; the error is Trino's. A table Trino shows
  but no catalogue knows answers its columns, an empty `table` and `column_context`, and
  `not_found` in `context_sources`, where `explain_table` answered `{"known": false}`.

## From 0.7.0 to 0.7.1

A security release: reads that Trino answers past a row filter or a column mask are refused by default. It also reads the user from `sub`: **with Keycloak, set `MCP_JWT_USER_CLAIM=preferred_username` before upgrading**, including when you follow the `0.7` image tag.

- `execute_query` refuses every command outside its allow-list (`SELECT`, `DESCRIBE` of a table, `SHOW CATALOGS`, `SHOW SCHEMAS`, `SHOW TABLES`, `SHOW COLUMNS`, `SHOW FUNCTIONS`) with `kind` `read_only`. An agent that ran `SHOW STATS`, `EXPLAIN`, `SHOW CREATE`, `SHOW GRANTS`, `SHOW ROLES`, `SHOW SESSION`, `DESCRIBE INPUT` or `DESCRIBE OUTPUT` now gets that refusal.
- `explain_query` answers `{"valid": true}` instead of `{"plan": "..."}`, and its errors are unchanged. A client that only checked a statement keeps working; one that read the plan must ask the administrator to open `EXPLAIN`.
- To keep the 0.7.0 behaviour for some of these commands, name them in `MCP_EXTRA_READ_COMMANDS`, for example `MCP_EXTRA_READ_COMMANDS="EXPLAIN, SHOW STATS"`. Do it only where no row filter or column mask needs to hold: these reads can show facts beyond a row filter or a column mask. The server says so at every start.
- **The user is read from `sub`**, the OpenID Connect standard, and no longer from `preferred_username` first. With Keycloak, whose `sub` is a UUID, set `MCP_JWT_USER_CLAIM=preferred_username` before upgrading (Entra ID, Okta and Dex also give `sub` an opaque value: name the claim your rules know). Otherwise, in `impersonation` mode Trino runs every query as the caller's UUID, which its rules do not know; in `jwt` mode Trino reads the user from its own `principal-field`, and only the audit line and the extensions see the UUID. A token without the claim is refused. `--check` prints the claim in use (`user from: ...`).
- For plugins: `is_read_only_sql(sql, session_catalog)` now refuses these commands too; pass `extra_reads=parse_extra_reads(...)` to open them.

## From 0.6 to 0.7

Nothing is removed or renamed. One helper for plugins changes its third argument, and the extension guards run differently in `oauth2` mode.

- Every error reply gains a `kind` key, and an `identifier` key when Trino names the object it could not resolve. `error` is exactly the string it was, and the audit codes are the same. A client that reads only `error` keeps working; one that wants to act on the failure can read `kind` (`syntax`, `column`, `table`, `schema`, `catalog`, `function`, `type`, `permission`, `invalid_argument`, `read_only`, `time_budget`, `unavailable`, `other`).
- A column Trino could not find (`COLUMN_NOT_FOUND`, named) in `execute_query` or `explain_query` adds a `hint` key to the error reply: it names the table, or each table, of the agent's own statement the column was written against, and advises `describe_table` on it. Only a table the caller sees is named, and the name comes from the statement, never from Trino. A client that reads only `error` and `kind` keeps working.
- A plugin that builds its error with `akko_mcp_trino.tools.error_reply` gets the `kind` for free. `refusal_reply(code, message)` takes an optional `kind`, `invalid_argument` by default.
- `list_catalogs`, `list_schemas` and `list_tables` answer one page at a time and gain a `next_offset` key: the `offset` to call again with for the next page, or `null` on the last one. `truncated` is kept, and is true exactly when `next_offset` is not `null`. A client that read only the first page keeps working; one that wants the rest calls again with `offset=next_offset`. The advice changes: a `truncated` list is no longer the end, read on with `next_offset`.
- `list_schemas` and `list_tables` read `information_schema.schemata` and `information_schema.tables` instead of `SHOW SCHEMAS` and `SHOW TABLES`. Trino filters `information_schema` by the caller's rights, so a schema the caller may not see shows no row, as a schema that does not exist. `list_tables` checks an empty page against the schemas the caller sees and answers `{"error": "Schema <catalog>.<schema> not found or not visible", "kind": "schema"}` for both, as `SHOW TABLES` failed before; a visible empty schema answers an empty list.
- `list_catalogs` reads at most `MCP_MAX_CATALOGS` catalogs (10000 by default) and answers an error above it: raise the bound if a deployment shows more.
- A new tool, `describe_schema`, reads `system.jdbc.columns` and `system.metadata.table_comments`, by statements the server builds. The advice on the engine's policy changes: refuse the `system` catalog **except** reading `system.jdbc` and `system.metadata`, which Trino filters for each user as it does `information_schema`. A policy that refuses them keeps every other tool working; `describe_schema` then answers an error that names what to allow. The agent's SQL is still refused on all of `system`.
- A new tool, `search_columns`, reads the same two views the same way, and is the first tool an agent is told to call: `search_columns` to find where the data lives, then `describe_schema`, then `execute_query`. It looks for every word of its text in the names and comments of columns and of their tables, and answers both `tables` and `matches` (columns); a table found by its own name or comment comes without its columns. A search of several words that found nothing together goes on with each word alone: its rows carry `words` and the answer `partial: true`. A complete search that found nothing adds `hint`; every page of the per-word pass carries one too (call again with `next_cursor`, pick among partial matches, or nothing was found). `MCP_SEARCH_MAX_WORDS` (8) and `MCP_SEARCH_MAX_WORD_LENGTH` (64) bound its text. A client that reads its answer should expect these keys. Its answer is complete only when `complete` is true; otherwise `not_searched` says what was left and why, and `next_cursor` resumes the search. It needs a call budget (`MCP_CALL_TIMEOUT_SECONDS` above 0, the default) to search every catalog; without one it searches a named catalog only, and the server warns of it at start, in `--check` and in its initialization instructions. `MCP_SEARCH_RESERVE_SECONDS` must stay below `MCP_CALL_TIMEOUT_SECONDS`, or the server refuses to start; set to 0 it is warned of, since a search may then end in the call's own `time_budget` error.
- The `initialize` result now carries the package version as the server's version (it was empty). The server name is unchanged.
- `MCP_DESCRIBE_SCHEMA_TABLES` (tables per `describe_schema` page) is 20 by default and at most 100; a larger value, like a value below 1, refuses to start. `MCP_DESCRIBE_SCHEMA_COLUMNS` (1000), `MCP_SEARCH_RESERVE_SECONDS` (2), `MCP_SEARCH_MIN_LENGTH` (3) and `MCP_MAX_CATALOGS` (10000) are new, with defaults that need no change.
- With `TRINO_IDENTITY_MODE=oauth2` over stdio, the extension guards (`before_auth`, `after_auth`) no longer run once at start: they run on every request that is not discovery (`initialize`, `ping`, the `*/list` methods, notifications), after Trino named the user, so `before_auth` already sees the `principal`, and a binding lasts one request. A guard that refuses no longer keeps the server from starting: it refuses each call, with an `INVALID_REQUEST` error that carries the guard's reason and `message`. A guard that relied on running at start, or without a principal, must be adapted.
- `TRINO_IDENTITY_MODE=oauth2` no longer opens the browser at start: the login waits for the first request that needs Trino. Only the identity check (`SELECT current_user`) runs before a user is admitted.
- New advice to administrators: set `hide-inaccessible-columns=true` in Trino's `config.properties`, so a `SELECT *` drops a column the policy hides instead of being refused with an error that names it.
- `safe_sql_string` keeps a backslash as it is: a plugin that relied on it being doubled built a different value than the one it meant.
- A plugin that called `listing_reply(key, items, truncated)` passes the next page's offset, or `None`, instead: `listing_reply(key, items, None)` for a complete list. A bool is refused with `TypeError`, so an old call fails loudly rather than answer a wrong `truncated`.

## From 0.5 to 0.6

0.6.0 makes the defaults safe and stops passing the caller's token on to Trino.
A 0.5 configuration that relied on the defaults, or on `jwt` mode, no longer
starts as it is: `akko-mcp-trino --check` says what is missing. Nothing changes
in the six tools, the read-only guard or the audit line.

### Breaking changes

| What | 0.5 | 0.6 |
|---|---|---|
| `TRINO_IDENTITY_MODE` default | `service` (every query as `TRINO_USER`) | `jwt` (every query as the caller) |
| `MCP_AUTH_ENABLED` default | `false` | `true` |
| `MCP_AUTH_REQUIRED` default | `false` | `true` |
| `jwt` mode | sends Trino the caller's own token | sends Trino a token obtained by token exchange (RFC 8693); needs `TRINO_TOKEN_EXCHANGE_*` |
| Accepted token audience | `MCP_OIDC_AUDIENCE`, which could be Trino's | this server's own (`MCP_OIDC_AUDIENCE` or `MCP_RESOURCE_URL`); a token for Trino is refused, and so is a configuration that would accept one |
| Auth on without an audience | started, refused every token | refuses to start |
| `MCP_AUTH_REQUIRED=true` with `MCP_AUTH_ENABLED=false` | started, refused every request | refuses to start |
| `jwt` or `impersonation` with the door open | `jwt` started, failed each query | refuses to start |
| `TRINO_QUERY_TIMEOUT_SECONDS` default | `0` (no limit) | `60` |
| `MCP_CALL_TIMEOUT_SECONDS` default | `0` (no limit) | `120` |
| `TRINO_MAX_ROWS=0`, negative budgets | accepted | refuse to start |
| `execute_query` annotations with `TRINO_READ_ONLY=false` | read-only | `readOnlyHint: false`, `destructiveHint: true` |
| Custom `mcp_factory` (Python) | `factory(name)` | also `factory(name, instructions=...)` when the configuration has warnings |

### You ran `service` mode (the 0.5 default)

Name it, and keep the door you had:

```bash
export TRINO_IDENTITY_MODE=service
# with a door (recommended):
export MCP_JWKS_URL=... MCP_OIDC_ISSUER=... MCP_OIDC_AUDIENCE=<this server's audience>
# or without one, locally only:
export MCP_AUTH_ENABLED=false MCP_AUTH_REQUIRED=false
```

The server now warns, at start and to every host, that every query runs as
`TRINO_USER`. Consider `jwt` or `impersonation`, so that Trino decides for each
user.

### You ran `jwt` mode

In 0.5 the caller's token went to Trino, so its audience was usually Trino's
(`MCP_OIDC_AUDIENCE=trino`, say). In 0.6 the token is issued for this server and
exchanged for one for Trino.

1. At the identity provider, create a confidential client for this server (say
   `akko-mcp`), allowed to exchange tokens, with Trino's audience available to
   it. With Keycloak: *Client authentication* on, *Standard token exchange*
   on, and an audience mapper for the Trino client.
2. Have the clients of your MCP hosts issue tokens whose audience is this
   server (an audience mapper for `akko-mcp`), and no longer Trino's.
3. Configure the server:

   ```bash
   export MCP_OIDC_AUDIENCE=akko-mcp
   export TRINO_TOKEN_EXCHANGE_URL=https://idp.example.com/realms/data/protocol/openid-connect/token
   export TRINO_TOKEN_EXCHANGE_CLIENT_ID=akko-mcp
   export TRINO_TOKEN_EXCHANGE_CLIENT_SECRET=...
   export TRINO_TOKEN_EXCHANGE_AUDIENCE=trino
   export TRINO_TOKEN_EXCHANGE_VERIFY=/path/to/ca.pem   # if the provider's CA is not a public one
   ```

4. Trino keeps its JWT authenticator and its `required-audience`: it now
   receives tokens for that audience from the exchange.

If your provider cannot exchange tokens, use `impersonation` instead
(below). Nothing falls back to it, or to `service`, by itself.

### Your provider cannot exchange tokens: `impersonation`

```bash
export TRINO_IDENTITY_MODE=impersonation
export TRINO_USER=mcp-service
export TRINO_CLIENT_CERT=/certs/mcp-service.crt   # or TRINO_PASSWORD, over https
export TRINO_CLIENT_KEY=/certs/mcp-service.key
```

In Trino, authenticate that account (certificate or password authenticator)
and let it, and only it, impersonate the users agents act for:

```json
{"impersonation": [{"original_user": "mcp-service", "new_user": ".*", "allow": true}]}
```

### You relied on unbounded queries

Set `TRINO_QUERY_TIMEOUT_SECONDS=0` and `MCP_CALL_TIMEOUT_SECONDS=0` to keep
0.5's behaviour, or larger values. `--check` prints the budgets in force.

### You wrote an extension or embed the server

- An identity mode that sends Trino a token for the caller must obtain one for
  Trino, never forward the caller's. `JwtIdentity.trino_token(bearer)` now
  performs the exchange; an override must not return `bearer`.
- A custom `mcp_factory` receives `instructions=` when the configuration has
  warnings.
- `Config` has new fields with defaults; code that builds a `Config` by hand
  gets `trino_identity_mode="jwt"` unless it names another mode.
