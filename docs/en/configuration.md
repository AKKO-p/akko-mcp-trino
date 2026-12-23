# Configuration

**English** · [Français](../fr/configuration.md)

The server reads every setting from the environment; nothing is hardcoded. An extension reads its
own variables from the same environment. `akko-mcp-trino --check` prints the effective
configuration, never a secret. A "startup error" below means the server refuses to start and
says why.

A boolean setting takes `true` or `false` only, whatever the case and surrounding spaces. Any
other value (`1`, `yes`, a typo) is a startup error, and `--check` names the variable, the value
received and the values allowed: a setting that protects the server is never read as off by
accident. A number of seconds is a finite number: `nan` and `inf` are startup errors.

## Trino

| Variable | Meaning | Default |
|---|---|---|
| `TRINO_HOST`, `TRINO_PORT` | the coordinator | `localhost`, `8080` |
| `TRINO_USER` | the server's own Trino account. In `service` mode, every query runs as this account; in `impersonation` mode, it authenticates and impersonates the caller; ignored in `oauth2` mode | `trino` |
| `TRINO_PASSWORD` | its password, sent with Basic authentication; refused over `http`. `--check` says whether one is set, never which | none |
| `TRINO_CLIENT_CERT`, `TRINO_CLIENT_KEY` | a client certificate and its key (PEM paths) the account authenticates with instead (mTLS); https only | none |
| `TRINO_CATALOG` | the session catalog, where a name without a catalog is read. Set it to a catalog that holds your data, such as `iceberg`: with `system`, such names are refused | `system` |
| `TRINO_READ_ONLY` | refuse writes in `execute_query` | `true` |
| `MCP_EXTRA_READ_COMMANDS` | read commands refused by default, enabled one by one, comma-separated: `EXPLAIN` (also enables the plan in `explain_query`), `SHOW STATS`, `SHOW CREATE`, `SHOW GRANTS`, `SHOW ROLES` (with `SHOW CURRENT ROLES` and `SHOW ROLE GRANTS`), `SHOW SESSION`. Read [Security](security.md#the-statements-an-agent-may-send) before enabling one. Announced at every start and to every host; an unknown name is a startup error | none |
| `TRINO_SOURCE` | the source Trino records for every query (`X-Trino-Source`) | the server name |
| `TRINO_TRACE_TOKEN` | `request_id`: every query of a call carries the call's `request_id` as its trace token (`X-Trino-Trace-Token`), which Trino's event listeners and `/v1/query` keep; `off` sends none. See [Operations](operations.md#what-trino-receives) | `request_id` |
| `TRINO_CLIENT_INFO` | `on`: every query carries a compact JSON of its call in `X-Trino-Client-Info` (`app`, `v`, `request_id`, `tool`, `mcp_client`, `client_id`, `trace_id`, and `subject` in `service` mode only), 1 KiB at most; `off` sends none | `on` |
| `TRINO_CLIENT_TAGS` | `on`: every query of a call carries the client tags `request_id=<id>` and `tool=<tool>`; `off` sends neither. The tags of the filter by Trino's rights (`mcp-gate`) and of `profile_table` are sent either way | `on` |
| `TRINO_SQL_COMMENT` | `on`: every query of a call starts with `/* akko-mcp-trino request_id='<id>' tool='<tool>' */`, so that an audit that keeps the statement and nothing else (a policy engine's) names the call; `off` sends the statement as it is | `off` |
| `TRINO_HTTP_SCHEME` | `http` or `https`; a password is never sent over `http` | `http` |
| `TRINO_VERIFY` | TLS verification: `true`, `false`, or the path of a CA bundle to check Trino's TLS chain against. A value such as `1`, `0`, `yes` or `no` is a startup error, and so it is for `TRINO_TOKEN_EXCHANGE_VERIFY` | `true` |
| `TRINO_REQUEST_TIMEOUT_SECONDS` | timeout of one HTTP request of the Trino client. A query with a time budget waits no longer than that budget for one request, and makes only the attempts that fit in it (3 at most): a Trino that accepts connections and never answers costs the budget, not three times this timeout | `30` |
| `TRINO_CANCEL_TIMEOUT_SECONDS` | how long the server waits for Trino to confirm the cancel of a query, more than 0. A cancel that is not confirmed is sent again a few times in the background; the call does not wait for it, and nothing more of the query is read | `2` |
| `TRINO_MAX_PAGE_BYTES` | the most bytes of one page of Trino's answer, decompressed, 2097152 or more. The server asks for pages of 1 MB; only a row larger than that makes a larger page. Past the bound, the query is stopped and the error names this setting. The memory of the process follows it: two large pages are read at once, no more | `33554432` |
| `TRINO_IDENTITY_MODE` | who the server is for Trino: `jwt`, `impersonation`, `oauth2` or `service` (see [Identity](identity.md)). An extension may add others; an unknown mode is a startup error | `jwt` |
| `TRINO_TOKEN_EXCHANGE_URL` | `jwt`: the identity provider's token endpoint (https only). One exchange lasts `TRINO_REQUEST_TIMEOUT_SECONDS` at most in all; calls that arrive together with the same token share one exchange | none (required in `jwt`) |
| `TRINO_TOKEN_EXCHANGE_CLIENT_ID`, `TRINO_TOKEN_EXCHANGE_CLIENT_SECRET` | `jwt`: this server's confidential client at the identity provider, sent with Basic authentication. `--check` never prints the secret | none (required in `jwt`) |
| `TRINO_TOKEN_EXCHANGE_AUDIENCE` | `jwt`: the audience of the token requested for Trino, the one Trino's `required-audience` names; never an audience this server accepts | none (required in `jwt`) |
| `TRINO_TOKEN_EXCHANGE_SCOPE` | `jwt`: scopes to request with this token, space-separated | none |
| `TRINO_TOKEN_EXCHANGE_VERIFY` | TLS verification of the token endpoint: `true`, `false`, or a CA bundle path | `true` |

## Bounds and time budgets

| Variable | Meaning | Default |
|---|---|---|
| `TRINO_MAX_ROWS` | result cap, at least 1. The server reads one more row to say whether the answer was `truncated`. Also the size of one page of a listing | `100` |
| `TRINO_QUERY_TIMEOUT_SECONDS` | time budget of one query: past it, the server cancels the query in Trino. `0` leaves the limit to Trino | `60` |
| `MCP_CALL_TIMEOUT_SECONDS` | time budget of one tool call, every query of the call included, counted from the call's arrival. Past it, no query starts, the running query is cancelled and the agent gets an error, within half a second, whatever the call still waits on. `0` sets no budget | `120` |
| `MCP_PROGRESS_SECONDS` | seconds between two progress notifications while a tool call runs, sent only to a client that asked for them (`progressToken`): the seconds elapsed, nothing of the statement nor of the data. The rows still come once, with the answer. 1 or more, or `0` for none | `5` |
| `MCP_MAX_SQL_CHARS` | longest statement `execute_query` and `explain_query` read, in characters, at least 1000. A longer one is refused (`invalid_argument`) before it is parsed | `100000` |
| `MCP_MAX_SQL_NESTING` | deepest nesting of round and square brackets in a statement of `execute_query` and `explain_query`, at least 8. Brackets in a string, a quoted name or a comment do not count. A deeper statement is refused (`invalid_argument`) before it is parsed: a cheap first refusal, the parse deadline below bounds the rest | `32` |
| `MCP_MAX_RESULT_BYTES` | most JSON bytes in one `execute_query` answer, at least 1000. Rows are added in order while the answer stays within it; the first that would not fit, and those after it, are left out (`truncated` true, `truncated_reason` `bytes`). It measures the text the tool returns | `1048576` |
| `MCP_MAX_CELL_CHARS` | most characters of one cell of an `execute_query` answer, at least 1. A longer text is cut; a binary value (served as hexadecimal), an array, a map, a row, a number or a date whose JSON text is longer is replaced by that text cut. `cut_columns` names the columns that had a cell cut | `4000` |
| `MCP_COMMENT_CHARS` | most characters of a comment Trino holds on a table or a column, as `describe_table`, `describe_schema` and `search_columns` serve it, at least 1. A comment is cleaned of control, format and separator characters, as catalog text is, then cut; the entry says `"cut": ["comment"]` (`comments_cut` lists the columns in `describe_table`) | `1000` |
| `MCP_CLEAN_CELLS` | `true`: the text values of the rows of `execute_query`, of the `sample` of `describe_table` and of the `min` and `max` of `profile_table` are cleaned of control, format and separator characters as comments are (newline and tab stay), text inside an array, a map or a row included, before `MCP_MAX_CELL_CHARS` applies; `cleaned_columns` (`"cleaned"` in `profile_table`) says what was cleaned. `false`: the values are served as Trino returns them. Off by default, because some of these characters are legitimate and only hidden text is removed (see [Security](security.md#the-statements-an-agent-may-send)) | `false` |
| `MCP_SQL_PARSE_SECONDS` | time, in seconds, a worker process has to parse and check one statement of `execute_query` or `explain_query`, above 0 and 300 at most. Past it, the worker is killed and replaced and the call refused (`time_budget`); a call that has not had its turn and a free worker within it is refused too, so one call waits at most twice this time: for its turn and a worker, then for its answer | `2` |
| `MCP_SQL_PARSE_WORKERS` | number of worker processes that parse the statements, at least 1, started on first use. Each caller has one statement checked at a time, so it holds one worker at most; a second call meanwhile waits its turn, and is refused (`busy`) if its turn has not come within `MCP_SQL_PARSE_SECONDS`. Calls without a verified caller count as the configured Trino account and share one such turn | `2` |

## Calls at once and rate limits

Every tool call runs through the same gate: the rate limits first, then a slot among the calls
at once, then the call's budget. A call the gate refuses runs nothing: the agent receives an
MCP tool error (`isError: true`) whose text is `{"error", "kind", "hint", "retry_after_seconds"}`,
`kind` being `busy` or `rate_limited`, and the audit writes a `refused` line (see
[Operations](operations.md#a-refused-request)). `retry_after_seconds` is a whole number of seconds:
until the bucket holds one more call for `rate_limited`, `2` for `busy`, a short fixed pause, since
the server cannot know when a slot frees. Every limit is kept in the memory of each process, so it applies
per replica: read [Security](security.md#rate-limits) for what that means with several replicas,
and for the limit of the whole service, which belongs in the gateway.

| Variable | Meaning | Default |
|---|---|---|
| `MCP_MAX_CONCURRENT_CALLS` | tool calls one server process runs at once, from 1 to 1024, each in a thread of its own. Past them, a call is refused `busy` at once, never queued. A call answered at its deadline keeps its slot until its thread really ends | `32` |
| `MCP_MAX_CONCURRENT_CALLS_PER_CALLER` | how many of those calls one caller may run at once, up to 1024, `0` for no limit of its own. The caller is the same as for the rate limit below. Past it, only that caller is refused `busy`, and the audit says `caller_busy`, so that one agent that fans out its calls cannot take every slot. Calls without a verified caller count as one caller: with `MCP_AUTH_ENABLED=false`, or every user behind one technical account, set `0` or a larger value | `4` |
| `MCP_RATE_LIMIT_CALLER_PER_MINUTE` | calls a minute each caller may make, `0` for no limit. The caller is the verified subject; without one, in `service` mode, every call counts as `TRINO_USER`, and otherwise as one shared caller | `600` |
| `MCP_RATE_LIMIT_CALLER_BURST` | calls a caller may make at once before the rate applies, from 1 to 1000000 | `60` |
| `MCP_RATE_LIMIT_CLIENT_PER_MINUTE` | calls a minute each client application may make, whoever its user, `0` for no limit. The application is the verified `client_id` of the token (`MCP_JWT_CLIENT_CLAIMS`); a call without one has no such limit. Off by default: every user of one desktop host may share its `client_id` | `0` |
| `MCP_RATE_LIMIT_CLIENT_BURST` | calls an application may make at once before the rate applies, from 1 to 1000000 | `600` |

## Listings and search

| Variable | Meaning | Default |
|---|---|---|
| `MCP_MAX_CATALOGS` | maximum number of catalogs `list_catalogs` reads before paging, `system` excluded; at least 1. Above it, the tool returns an error, never a truncated list | `10000` |
| `MCP_DESCRIBE_SCHEMA_TABLES` | maximum number of tables in one page of `describe_schema`, from 1 to 100. A page reads each of its tables through its own branch, so its cost grows with the page | `20` |
| `MCP_DESCRIBE_SCHEMA_COLUMNS` | maximum number of columns in one page of `describe_schema`, at least 1. The first table of a page comes whole however wide, and a page shortened for this budget says so | `1000` |
| `MCP_DESCRIBE_MAX_COLUMNS` | maximum number of columns of a table that `describe_table` reads, page by page, from 1 to 100000. Past it, the answer says `columns_cut` | `5000` |
| `MCP_SEARCH_MIN_LENGTH` | shortest word `search_columns` searches, at least 1. Shorter words are ignored, and a text with none left is refused | `3` |
| `MCP_SEARCH_MAX_WORDS` | maximum number of words in a `search_columns` text, at least 1. Above it, the search is refused before Trino is called | `8` |
| `MCP_SEARCH_MAX_WORD_LENGTH` | longest word `search_columns` accepts, not below `MCP_SEARCH_MIN_LENGTH`. A longer word is refused before Trino is called | `64` |
| `MCP_SEARCH_CONCURRENCY` | the catalogs one call of `search_columns` reads at once, from 1 to 32: as many metadata statements in flight in Trino for that call. Raising it past 8 mostly adds metadata load on Trino, with little gain. | `8` |
| `MCP_SEARCH_MAX_THREADS` | maximum number of `search_columns` reads in flight in the threads of one process, all calls together, from 1 to 256. A call that finds no free thread reads its next catalog itself | `32` |
| `MCP_SEARCH_RESERVE_SECONDS` | seconds of the call's budget that `search_columns` keeps in reserve, so that it returns what it searched before the call runs out. 0 or more, below `MCP_CALL_TIMEOUT_SECONDS` when that is set. `0` triggers a warning | `2` |

## Identity

| Variable | Meaning | Default |
|---|---|---|
| `MCP_AUTH_ENABLED` | verify the callers' bearer tokens (token verification) | `true` |
| `MCP_AUTH_REQUIRED` | refuse with `401` a request without a valid token. In `jwt` and `impersonation` modes, the server refuses to start without it. In `oauth2` mode, it adds an MCP token check and never disables the Trino login | `true` |
| `MCP_JWKS_URL` | the identity provider's JWKS endpoint | none (required when authentication is enabled) |
| `MCP_OIDC_ISSUER` | the issuer a token must carry | none (required when authentication is enabled: empty, the server refuses to start) |
| `MCP_OIDC_AUDIENCE` | the audience a token must carry: the one the identity provider gives tokens issued for this server (RFC 8707); never Trino's | none (this or `MCP_RESOURCE_URL` is required when authentication is enabled) |
| `MCP_RESOURCE_URL` | this server's canonical URL, such as `https://mcp.example.com/mcp`. It is accepted as an audience, and named in the protected resource metadata the server then publishes (RFC 9728) and in the challenge of a `401` | none |
| `MCP_JWT_LEEWAY_SECONDS` | tolerance on `exp`, `nbf` and `iat` for clock drift between the issuer and this server | `30` |
| `MCP_JWKS_TIMEOUT_SECONDS` | the most seconds one read of the JWKS may take in all, above 0. Past it the read has failed, even when the identity provider is still sending | `5` |
| `MCP_JWKS_CACHE_SECONDS` | how long the keys read from the JWKS are kept before they are read again, at least `MCP_JWKS_MIN_REFRESH_SECONDS` | `300` |
| `MCP_JWKS_MIN_REFRESH_SECONDS` | the shortest interval between two reads of the JWKS, a failed read included, 1 or more: a token naming a key the server does not hold causes a read only once this interval has passed (see [Security](security.md#authentication)) | `30` |
| `MCP_JWT_USER_CLAIM` | the claim that names the user, as your access rules know it. Keycloak, Entra ID, Okta and Dex put an opaque id in `sub`: name another claim, such as `preferred_username`, `upn` or `uid`. A token without the claim is refused; no other claim is tried | `sub` |
| `MCP_JWT_ALGORITHMS` | the signature algorithms a caller's token may use, comma-separated, among `RS256`, `RS384`, `RS512`, `PS256`, `PS384`, `PS512`, `ES256`, `ES384` and `ES512` (for example `RS256,RS512` for an identity provider that signs with either). A shared-secret algorithm (such as `HS256`) or `none` is a startup error | `RS256` |
| `MCP_JWT_CLIENT_CLAIMS`, `MCP_JWT_SCOPE_CLAIMS` | the claims that name the application that asked for a token, and those that hold its scopes, comma-separated, in order: the first one the token carries wins. A scope claim is a space-delimited string or a list of strings; any other value means no scope. Keycloak: the defaults; Entra ID: `azp` or `appid` depending on the token version, and `scp`; Okta: `cid` and `scp` (see [Modules](modules.md)) | `azp,client_id`, `scope` |
| `MCP_ALLOWED_HOSTS` | Host header filter (the SDK's DNS rebinding protection): `host` or `host:port` entries, comma-separated, `host:*` for any port (the only wildcard). Empty serves any Host | none (off) |
| `MCP_ALLOWED_ORIGINS` | web origins whose requests are accepted, comma-separated: a scheme, a host, and a port when it is not the default one (`https://app.example.com`), without path nor wildcard. A browser adds an `Origin` header to every POST of a web page, so to every MCP message; a request that carries one not listed is refused (403) before its token is read. An MCP host that is not a browser usually sends none, and is then not concerned. A GET to the page's own origin carries none: against DNS rebinding, set `MCP_ALLOWED_HOSTS` too. The public documents (`/.well-known/`) are served to anyone. The server sends no CORS header: a browser client on another origin also needs a gateway that does | none (every `Origin` refused) |

[Identity](identity.md#token-verification) says which combinations stop the server from starting.

## Serving

| Variable | Meaning | Default |
|---|---|---|
| `MCP_TRANSPORT` | `streamable-http`, `sse` or `stdio` | `streamable-http` |
| `MCP_PORT`, `MCP_HEALTH_PORT` | listening ports, HTTP transports only | `3000`, `3001` |
| `MCP_READY_TIMEOUT_SECONDS` | the most seconds `/ready` waits for Trino, above 0; past it, `/ready` answers `trino_timeout`. The probe runs in a thread of its own, one at a time, so `/health` never waits on Trino. Keep it under the readiness probe's `timeoutSeconds` (5 in the chart) | `3` |
| `MCP_READY_CACHE_SECONDS` | how long a failed answer of `/ready` is kept, 0 or more: frequent probes do not each reach Trino. `0` probes on every request | `5` |
| `MCP_READY_KEEP_SECONDS` | how long a `ready` answer of `/ready` is kept, when that is longer than `MCP_READY_CACHE_SECONDS`: a Trino that answers receives at most one probe a minute from each replica, none while agents' queries succeed, with the client tag `mcp-ready`. A Trino that stops is then seen within that time | `60` |
| `MCP_SERVER_NAME` | name announced to hosts | `trino-mcp` |
| `MCP_USER_TOKEN` | stdio only: the user's access token, verified like a bearer header | none (required when `MCP_AUTH_REQUIRED=true`) |
| `MCP_STATELESS_HTTP` | `streamable-http` only: `true` serves each request on its own, without a session, so any replica answers any client, whatever its protocol revision; `false` keeps a session per client in the process, and a client of a 2025 revision then needs an affinity to one replica. See [Several instances](scaling.md) | `true` |
| `MCP_SHUTDOWN_DELAY_SECONDS` | HTTP transports: on SIGTERM, seconds the server keeps serving, each answer closing its connection, so that the load balancer and the clients move to the other replicas | `5` |
| `MCP_SHUTDOWN_TIMEOUT_SECONDS` | HTTP transports: then, seconds the calls in flight have to end before the server cancels their Trino queries and exits. A client at rest is not waited for (see [A clean stop](scaling.md#a-clean-stop)) | `MCP_CALL_TIMEOUT_SECONDS`, else `TRINO_QUERY_TIMEOUT_SECONDS`, else `120` |
| `MCP_REQUEST_HEADER_SECONDS` | HTTP transports, both ports: seconds a connection has to send a complete request (its headers), 0 or more. Past it, the connection is closed and counted. A connection with a request in progress is never closed by it. `0` sets no limit | `30` |
| `MCP_REQUEST_BODY_SECONDS` | HTTP transports: seconds a request has to send its whole body, 0 or more. Past it, the request is answered `408` and its connection closed. `0` sets no limit. The size of a body is bounded too, by `MCP_MAX_SQL_CHARS` (see [Security](security.md#requests-that-never-end)) | `30` |

## Audit

| Variable | Meaning | Default |
|---|---|---|
| `MCP_AUDIT_MAX_NAMES` | the names each list of a call's audit record keeps (its tables, the tables whose description it served, the ids of its Trino queries), from 1 to 100000. The others are counted, once each, never written | `200` |
| `MCP_AUDIT_REFUSALS_PER_MINUTE` | the `refused` lines of one reason and one verified caller written a minute (the requests without a verified caller count together). Past it, one line counts the others (`repeated`), so that a flood of refused requests does not push the calls out of a pod's log. `0` writes every one | `600` |
| `MCP_AUDIT_REQUIRED` | `true`: no tool call runs while the audit line cannot be written, and an answer leaves only once its line is written. The agent then receives an error of `kind` `audit_unavailable`, and `/ready` answers 503. `false`: the calls are served, and the lines wait for room. See [When the log output breaks](operations.md#when-the-log-output-breaks) | `false` |
| `MCP_LOG_FORMAT` | the log lines: `text` (`LEVEL:logger:message`, as in earlier versions) or `json` (one JSON object a line, with `ts`, `level`, `logger`, and the audit's fields at the top level). Every audit line has its `ts` in both. See [Audit and logs](operations.md#audit-and-logs) | `text` |
| `MCP_LOG_LEVEL` | the level of the technical log lines: `DEBUG`, `INFO`, `WARNING` or `ERROR`. The audit is written at every level, through a handler of its own; no level writes a statement, a token or a value read, and the libraries that write request URLs or bodies (`httpx`, `httpcore`, `httpx2`, `httpcore2`, `urllib3`, `trino`, `sse_starlette`) never go below `WARNING`. See [Operations](operations.md#log-levels) | `INFO` |
| `MCP_SDK_LOG_LEVEL` | the level of the MCP SDK's own loggers (`mcp.*`, the audit excepted). At `INFO` they write session ids, at `DEBUG` the requests, statements included: raise it for a diagnosis only, and `--check` says so | `WARNING` |
| `MCP_OTEL` | `on` sends the server's own OpenTelemetry spans, one a request and one a Trino query of a tool call, without a statement, a message or a person, to the exporter the standard `OTEL_*` variables set; it needs the `otel` extra, or the server refuses to start. `off` sends none, and removes the MCP SDK's spans: see [OpenTelemetry](operations.md#opentelemetry) | `off` |
| `MCP_TRUSTED_PROXIES` | the proxies in front of the server, comma-separated CIDR or addresses: the audit reads the client's address from their `X-Forwarded-For`, from the right, up to the first address that is not one of them, the `X-Request-Id` they set names the request, and the `traceparent` header they set links a call's line to their trace (`trace_origin` `edge`); a client's own `X-Request-Id` or `traceparent` is never read. An address or a network that does not parse refuses to start | none: the address of the peer |

## Plugins and extensions

| Variable | Meaning | Default |
|---|---|---|
| `MCP_TOOL_PLUGINS` | comma-separated names of registrars installed under the entry point group `akko_mcp_trino.tools` | none |
| `MCP_EXTENSIONS` | comma-separated names of extensions installed under the entry point group `akko_mcp_trino.extensions`, the [modules](modules.md) included | none |

## Tools exposed

| Variable | Meaning | Default |
|---|---|---|
| `MCP_TOOLSETS` | comma-separated groups of built-in tools: `discovery` (`search_columns`, `list_catalogs`, `list_schemas`, `list_tables`, `describe_schema`, `describe_table`), `profile` (`profile_table`), `query` (`explain_query`, `execute_query`). Set to an empty value, no group | unset: every group, the nine tools |
| `MCP_TOOLS` | comma-separated built-in tools added to the groups | none |
| `MCP_EXCLUDE_TOOLS` | comma-separated tools left out, a plugin's or an extension's included; it wins over the two others | none |

A tool left out is not registered: it is absent from `tools/list`, and a call to it is refused
as one to an unknown tool. A name that is no group or no tool refuses to start, and so does a
choice that leaves no tool. The tools of `MCP_TOOL_PLUGINS` and `MCP_EXTENSIONS` belong to no
group: they are exposed unless `MCP_EXCLUDE_TOOLS` names them. None of these settings opens a
write: the read-only check is `TRINO_READ_ONLY`'s alone. Leaving out every `discovery` tool is
warned of, as the agent would then write its queries without listing or describing the tables.
`--check` and the start log say the tools exposed, and when they are fewer than nine the
instructions sent to MCP hosts list them. A later version may tie a group to a scope of the
caller's token.

## Modules

| Variable | Meaning | Default |
|---|---|---|
| `MCP_ALLOWED_CLIENTS` | `token-policy`: the clients a token may name, separated by commas or spaces | none: any client |
| `MCP_REQUIRED_SCOPES` | `token-policy`: the scopes a token must carry, every one, separated by commas or spaces | none |

## Profiling

| Variable | Meaning | Default |
|---|---|---|
| `MCP_PROFILE_MAX_COLUMNS`, `MCP_PROFILE_SAMPLE_ROWS` | maximum number of columns `profile_table` profiles in one call (1 to 500), and the rows its `sample` mode reads (at least 1) | `50`, `100000` |
| `MCP_PROFILE_MODES` | the modes `profile_table` allows, comma-separated, among `sample`, `bernoulli` and `full`. Empty or an unknown name is a startup error | `sample,bernoulli,full` |
| `MCP_PROFILE_VALUE_CHARS` | the characters of a text `min` or `max` it returns, or the bytes of a binary one. Trino reads one more and no further, and a longer value is cut. At least 1 | `200` |
| `MCP_PROFILE_TYPE_CHARS` | the characters of a column's type it returns, from 1 to 100000. A longer type is cut, with `"type"` in `cut`. `MCP_PROFILE_VALUE_CHARS` never cuts a type | `500` |
| `MCP_PROFILE_DESCRIBE_ROWS` | the rows of its `DESCRIBE` it reads, past the row cap, at least 1. A column past them cannot be named | `5000` |
| `MCP_PROFILE_CLIENT_TAG` | the client tag of its aggregate query (not of its `DESCRIBE`), for a Trino resource group: 1 to 100 letters, digits and `_ . : = / -` | `mcp-profile` |
| `MCP_PROFILE_TIMEOUT_SECONDS` | time budget of the aggregate query; Trino cancels the query when it runs out. The effective budget is the smallest non-zero value among this setting, `TRINO_QUERY_TIMEOUT_SECONDS` and `MCP_CALL_TIMEOUT_SECONDS`. `0` means "use the other two". A non-zero value must not exceed either of them when they are set. `--check` prints the effective budget | `0` |
| `MCP_PROFILE_MAX_CONCURRENT` | the `profile_table` calls one server process runs at once, from 1 to 64. Past them, a call immediately returns `"kind": "busy"` and sends no query | `4` |

## Context from a data catalog

| Variable | Meaning | Default |
|---|---|---|
| `MCP_CONTEXT_PROVIDERS` | comma-separated names of providers installed under the entry point group `akko_mcp_trino.context`; an unknown name is a startup error | none |
| `MCP_CONTEXT_TIMEOUT_SECONDS` | time budget of one context read, above 0 | `5` |
| `MCP_CONTEXT_RESERVE_SECONDS` | seconds of a tool call's budget kept back, so that the context ends before the call does. At least 0.3 when a provider is loaded (the server refuses less), 0 or more otherwise | `0.5` |
| `MCP_CONTEXT_MAX_CONCURRENCY` | maximum number of context reads in flight for one provider, at least 1. It counts the reads sent to the provider, until each really ends, a read cut at its deadline included. A call that needs only what another call is already reading waits for that read, within its own deadline, and takes no slot; nothing else bounds these waiting calls: there is one for each call in progress, and each ends at its own deadline. Only the call that sent a read judges the provider and may open its breaker; a call that waited on a read that failed or reached its sender's deadline says `unavailable`, or `partial` when tables were already served (`refused` and `error` are passed on as they are). Past the limit, a call that would send a read says `unavailable`, or `partial` when tables were already served, without waiting for the provider and without opening a breaker; a call whose tables are partly being read by another call and partly not does not wait for the part in flight | `32` |
| `MCP_CONTEXT_RETRY_AFTER_SECONDS` | delay before a source that is down is called again, 0 or more | `30` |
| `MCP_CONTEXT_REFUSED_RETRY_SECONDS` | delay before a source that refused the account is called again (`SIGHUP` lifts it at once), 0 or more | `3600` |
| `MCP_CONTEXT_BATCH` | the tables one read of a source holds, at least 1 | `50` |
| `MCP_CONTEXT_TTL_SECONDS` | how long a context read is kept, 0 or more | `900` |
| `MCP_CONTEXT_CACHE_BYTES`, `MCP_CONTEXT_TERMS_CACHE_BYTES` | the limits of the caches of tables and of glossary terms, at least 1. Each limit counts the length of the JSON form of the cached entries. The process holds about three to four times that in memory, so size the pod for it | `134217728`, `16777216` |
| `MCP_VISIBILITY_TTL_SECONDS` | how long what Trino listed for a caller is kept, 0 or more | `60` |
| `MCP_VISIBILITY_CACHE_BYTES`, `MCP_VISIBILITY_MAX_NAMES` | the limit of that cache, and the maximum number of names it keeps for one caller, at least 1. Each entry counts its key as well as its value. Measured with fresh strings, the process holds 3.6 to 8 times that in memory, so size the pod for eight times that | `33554432`, `10000` |
| `MCP_CONTEXT_REQUIRE_SELECT` | `true`: `describe_table` serves context only when Trino validates a select of the columns it lists. `describe_schema` and plugins are not affected (see [Context from a data catalog](catalog-context.md)) | `false` |
| `MCP_CONTEXT_CANARY` | one table, `catalog.schema.table`, that no caller of this server may see: context is served to a caller only while Trino hides it from them. Unset triggers a warning when a provider is loaded | none |
| `MCP_CONTEXT_TEXT_CHARS`, `MCP_CONTEXT_RESPONSE_CHARS`, `MCP_CONTEXT_MAX_COLUMNS` | the longest text of one context field, the longest context in one response, and the maximum number of columns described in one table, at least 1 | `500`, `60000`, `500` |
| `MCP_VISIBILITY_ENABLED` | removed in 0.8: the filter by Trino's rights cannot be turned off, and `false` is a startup error | none |

The `file` provider's own variables are in
[Context from a data catalog](catalog-context.md#the-file-provider).
