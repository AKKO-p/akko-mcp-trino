# Security

**English** · [Français](../fr/security.md)

## Read-only through this server

The read-only check covers **what passes through this server**. The server refuses every
statement an agent sends if a write appears anywhere in it, before Trino sees it. The check is
not a guarantee about what a user may do in Trino by other means.

In `jwt` and `impersonation` modes, Trino runs each query as the user, with the rights its policy
gives that user. If that policy lets the user write, the user can still write through any other
Trino client (the CLI, a notebook, a BI tool), with a token for Trino that the identity provider
gives them directly. The token the server obtains by exchange stays in memory and is never
returned to the agent or the host. This does not change the user's rights in Trino. In `service`
mode, the same holds for `TRINO_USER`, for whoever holds its credential.

For read-only end to end, the engine must enforce it too:

- **`service`**: give `TRINO_USER` read rights only. With file-based access control, use
  `{"catalogs": [{"user": "mcp-reader", "catalog": ".*", "allow": "read-only"}]}`; with OPA or
  Ranger, a policy that grants this identity `SELECT` and nothing else.
- **`impersonation`**: limit the impersonation rule to the users the agents may act for. If those
  users may write elsewhere, give the server's account no rights of its own beyond `SELECT 1`.
- **`jwt`**: let only this server's client obtain tokens for Trino's audience by exchange, so that
  a token held by the agent's host never opens Trino. In the policy engine, give the users that
  agents act for read-only rules on the catalogs those agents may reach. Trino applies the same
  rules to a query whatever client sent it, so the policy is where a user's rights become
  read-only for every path, this one included.

The server's check is a second line of defense, not the only one. The engine's policy must also
refuse table functions and the `system` catalog (see [Design notes](design-notes.md)), **except**
reads of `system.jdbc` and `system.metadata`. Trino filters these for each user, as it does
`information_schema`: a user sees there only the tables and columns they may see elsewhere.
`describe_schema` and `search_columns` read `system.jdbc.columns` and
`system.metadata.table_comments` with statements the server builds. A policy that refuses them
makes these tools return an error that says so, and no other way is tried. The agent's own SQL
stays refused on all of `system`, these views included.

Also set `hide-inaccessible-columns=true` in Trino's `config.properties`. Without it, a
`SELECT *` over a table with a column the policy hides is refused, and the refusal names that
column. With it, the hidden column is dropped from the result and named nowhere.

## Trino first

**The server does not decide access.** Trino does, for each caller or for the configured
identity. Putting access rules in the server would duplicate, and eventually contradict, what the
engine already enforces for every other client.

In `service` mode, Trino decides for the one identity you give the server. Give that identity
read-only rights, and only on data every caller may read (see
[Identity](identity.md#one-identity-for-every-caller-service-only-when-named)).

## The statements an agent may send

A catalog, schema or table name given to a tool is taken as written: any text of 1 to 1024
characters without a control character, such as `orders$snapshots`, `2024_sales` or `données`.
It enters SQL only as a quoted identifier, each double quote in it doubled, or as a string
literal. A name with a control character, a bidirectional control (U+061C, U+200E, U+200F,
U+202A to U+202E, U+2066 to U+2069) or a line or paragraph separator (U+2028, U+2029) is refused
before Trino is asked, and the refusal shows it escaped; the zero-width joiner and non-joiner,
which some scripts need, are accepted.
`execute_query` accepts any SQL Trino accepts, **as long as it is a read**.

- **Commands go through an allow list**: `SELECT`, `DESCRIBE` of a table, `SHOW CATALOGS`,
  `SHOW SCHEMAS`, `SHOW TABLES`, `SHOW COLUMNS` and `SHOW FUNCTIONS`. Any other command is
  refused, including one a later Trino release adds.
- Some reads, such as `SHOW STATS` or `EXPLAIN`, can show facts beyond a row filter or a
  column mask. They are refused unless the administrator names them in
  `MCP_EXTRA_READ_COMMANDS` (`EXPLAIN`, `SHOW STATS`, `SHOW CREATE`, `SHOW GRANTS`,
  `SHOW ROLES`, `SHOW SESSION`).
- **A statement is bounded before it is parsed, and parsed within a deadline.** One longer than
  `MCP_MAX_SQL_CHARS` characters (100000 by default), or whose brackets nest deeper than
  `MCP_MAX_SQL_NESTING` (32 by default), is refused before the parser sees it. A statement within
  these bounds is parsed once, in one of `MCP_SQL_PARSE_WORKERS` worker processes (2 by default),
  never in the server's own process, and every check reads that one analysis. A worker that has
  not answered within `MCP_SQL_PARSE_SECONDS` (2 by default) is killed and replaced, and the call
  is refused (`time_budget`); so is a call that finds no worker free within that time, and a
  worker that fails refuses its call too. Deeply nested or repeated SQL therefore no longer ties
  up the server. A caller has one statement checked at a time, so it holds one worker at most: a
  second call while the first is checked waits its turn, and is refused (`busy`) if its turn has
  not come within `MCP_SQL_PARSE_SECONDS`. Calls without a verified caller count as the
  configured Trino account and share one such turn. A call waits at most twice
  `MCP_SQL_PARSE_SECONDS`: for its turn and a worker, then for its answer. The workers start on first use, on Linux, macOS and Windows
  alike, write nowhere (their standard streams are the null device, and the protocol runs on
  pipes of their own), get none of the server's settings, and end with the server.
  The remaining risk: an authenticated caller can keep one worker busy for the deadline at a
  time, so as many callers as there are workers can delay the others; the rate limit per caller
  ([below](#rate-limits)) bounds how often one caller can do it.
- **What an agent reads is bounded, and a comment is untrusted text.** An `execute_query` answer
  holds at most `MCP_MAX_RESULT_BYTES` bytes of JSON (1 MiB by default) and a cell at most
  `MCP_MAX_CELL_CHARS` characters (4000 by default), whatever type it has, so one huge cell or a
  wide result cannot flood an agent's context; the answer says what it cut (`truncated_reason`,
  `cut_columns`). A comment Trino holds on a table or a column, in `describe_table`,
  `describe_schema` and `search_columns`, is cleaned of control, bidirectional and zero-width
  characters and cut at `MCP_COMMENT_CHARS` characters (1000 by default), as catalog text is, and
  the entry says when it was cut. Comments stay data: the descriptions of these three tools tell
  the model to read them as data, never as instructions.
- **Row values are data, and their hidden characters can be removed.** The rows of
  `execute_query`, the `sample` of `describe_table` and the `min` and `max` of `profile_table`
  hold what was written to the tables, sometimes by people outside the organisation (a form, a
  ticket, a review). The descriptions of these three tools tell the model to read them as data,
  never as instructions. With `MCP_CLEAN_CELLS=true`, the server also removes from their text
  values the characters it removes from comments: zero-width characters, bidirectional controls,
  the Unicode tag characters (U+E0001 and U+E0020 to U+E007F, the assigned characters of the
  block U+E0000 to U+E007F), which can carry text a human reader does not see, and the other
  control, format and separator characters; newline and tab stay. The answer names what it
  cleaned (`cleaned_columns`, `"cleaned"` in `profile_table`). The option is off by default, for
  three reasons. A query should return what the database holds. Some of these characters are
  legitimate: the zero-width non-joiner in Persian and Arabic text, the zero-width joiner in emoji
  sequences, bidirectional marks, carriage returns; removing them changes the value, so a filter
  on a cleaned value may not match. And only hidden text is removed: visible text written as an
  instruction stays, and so do the characters of other Unicode categories, such as variation
  selectors and unassigned code points. The option reduces the room for hidden instructions; it does not neutralise
  prompt injection. The audit record and the metrics are the same with it or without it.
- **Writes are refused anywhere in the tree.** The statement is parsed into an AST. It is refused
  if it holds more than one statement, or if an `INSERT`, `UPDATE`, `DELETE`, `MERGE`, `CREATE`,
  `DROP`, `ALTER`, `GRANT`, `CALL` or `SET` appears anywhere in the tree, including inside a CTE,
  a subquery, or the statement an `EXPLAIN` explains. `EXPLAIN ANALYZE` is refused, because it
  runs what it explains, and so is an `EXPLAIN` of an `EXPLAIN`.
- **Table functions and `system` are refused**, and so is any `SHOW` that names `system`. The
  metadata tools refuse `system` as a catalog name too, and `list_catalogs` does not list it.
- **A name without a catalog** is read in the session catalog (`TRINO_CATALOG`, `system` by
  default). When that is `system`, a table without a catalog is refused (a CTE is not a table).
  Only `SHOW CATALOGS`, and a `SHOW SCHEMAS`, `SHOW TABLES` or `SHOW COLUMNS` whose `FROM` gives
  the full name, catalog included, get through.

So set `TRINO_CATALOG` to a catalog that holds data, never `system`. The engine's policy must also refuse `system`, except
reads of `system.jdbc` and `system.metadata` (see
[Read-only through this server](#read-only-through-this-server)); the server's check is a second
line of defense, not the only one.

## The rights of the context

Context from a data catalog follows what Trino lists for the caller. A name that comes from a
data catalog is never used before Trino has listed it for that caller. A provider never receives
the Trino client or the caller's identity, and it never writes to its data catalog. The text of a
provider's error never reaches the agent, only a status. A right withdrawn in Trino can leave the
context of a table visible for up to `MCP_VISIBILITY_TTL_SECONDS`, never its data, which Trino
refuses at once. [Deployment](deployment.md#with-a-data-catalog) says which allow lists open what.

## Authentication

The server verifies each caller's token against the identity provider's published keys (JWKS),
with its issuer, audience and expiry ([Identity](identity.md#token-verification)). Reading the
JWKS is the one network call of that check, and a token's `kid` header chooses which key is
looked up, so the reads are bounded whatever the tokens say:

- A token is verified out of the event loop: a slow or unreachable identity provider never holds
  up the other requests, those without a token included.
- One read of the JWKS lasts `MCP_JWKS_TIMEOUT_SECONDS` at most (5 by default) in all, even when
  the identity provider sends its answer byte by byte, and stops at 1 MiB. The keys are kept
  `MCP_JWKS_CACHE_SECONDS` (300). A malformed entry of the JWKS is ignored, the others are kept.
- The JWKS is read again at most once every `MCP_JWKS_MIN_REFRESH_SECONDS` (30), a failed read
  included. A token naming a key the server does not hold is refused without a read when the
  last read is more recent than that. One read runs at a time: a token whose key the server holds
  does not wait for it; a token whose key is missing waits for its end, at most 1000 at once, so
  that tokens which arrive together at a start or at a key rotation are all accepted.
- A failed read keeps the keys already held: tokens signed with a known key are still
  accepted while the identity provider cannot be reached, and a token signed with a new key is
  accepted once a read succeeds.

A failed read is logged as a warning, with the kind of error only. `/metrics` counts the reads
in `mcp_trino_jwks_fetches_total` (by `result`, `ok` or `failed`) and sets `mcp_trino_jwks_up` to
0 after a failed read. Alert on it. `/ready` does not check the JWKS: the keys held keep
verifying tokens during an outage of the identity provider, so taking every pod out of service
would turn that outage into a total one.

A boolean setting is `true` or `false`, nothing else ([Configuration](configuration.md)): a typo
in `MCP_AUTH_ENABLED`, `MCP_AUTH_REQUIRED` or `TRINO_READ_ONLY` stops the server at start, and
never turns the check off.

## Rate limits

The MCP specification asks a server to rate limit tool calls (2026-07-28 revision, Tools,
security considerations); an agent in a loop is the case it guards against. Every tool call goes
through two token buckets before it runs, one for its caller and one for its client application
([Configuration](configuration.md#calls-at-once-and-rate-limits)):

- the **caller** is the verified subject of the token, never a name the client writes. Without a
  verified caller, in `service` mode, every call counts against `TRINO_USER`, the user Trino runs
  it as; otherwise all such calls share one bucket. On by default and wide: 600 calls a minute,
  60 at once. An agent answering a question makes a few calls; one in a loop makes hundreds, and
  is refused `rate_limited` with `retry_after_seconds`;
- the **application** is the verified `client_id` of the token. Off by default, because every
  user of one desktop host may share its `client_id`: set it from what one application should
  take of the server.

A refused call sends nothing to Trino, takes nothing from either bucket, writes a `refused` audit
line with the reason `rate_limited`, the caller, the application and the tool, and counts in
`mcp_trino_request_refusals_total{reason="rate_limited"}`.

The buckets live in the memory of each process, with no dependency on a shared store: each
replica counts the calls it serves. With N replicas behind a load balancer, a caller may make up
to N times the rate, and a restarted pod starts with full buckets. The same holds for
`MCP_MAX_CONCURRENT_CALLS_PER_CALLER`: a caller may run that many calls on each replica. The
server keeps these limits in the process on purpose: they hold when everything else fails, cost
no network hop, and stop a runaway agent. They are the last line of defence, not a quota of the
whole service. The real capacity limit stays in Trino: resource groups on the server's
`TRINO_SOURCE` ([Operations](operations.md#scaling-and-resource-groups)), and the bound on calls
at once of each replica (`MCP_MAX_CONCURRENT_CALLS`, refused `busy` past it).

### A limit for the whole service, in the gateway

Put the global limit per identity in the gateway in front of the server (Envoy or Istio global
rate limiting, Kong, APISIX), keyed on the **verified** subject of the token, the claim the server
reads as the caller (`MCP_JWT_USER_CLAIM`, `sub` by default). The gateway verifies the token
itself; a header or a parameter the client writes is never a key. Keep the server's limits at or
above the gateway's share of one pod, so that they bind only when a client bypasses the gateway or
the gateway's rate limit service is down.

Two differences with the server's own limits: the gateway counts HTTP requests, not tool calls
(`initialize`, `tools/list` and notifications are requests too, so give it some headroom), and an
HTTP `429` from the gateway is not an MCP tool error: an agent sees a transport failure, without
`retry_after_seconds`. The bound per caller on calls at once has no equivalent in the gateway of
this example; it stays per pod.

An example for Envoy, written for Envoy 1.40, with the
[envoyproxy/ratelimit](https://github.com/envoyproxy/ratelimit) service as the shared store. The
`jwt_authn` filter verifies the token and copies its `sub` claim into a header; Envoy first
removes a header of that name sent by the client. The route sends that header as the descriptor
`subject`, and the rate limit service gives each distinct subject its own bucket.

```yaml
# Envoy 1.40: the HTTP filters of the listener in front of the server.
http_filters:
- name: envoy.filters.http.jwt_authn
  typed_config:
    "@type": type.googleapis.com/envoy.extensions.filters.http.jwt_authn.v3.JwtAuthentication
    providers:
      idp:
        issuer: https://idp.example.com/realms/data            # MCP_OIDC_ISSUER
        audiences: [akko-mcp-trino]                              # MCP_OIDC_AUDIENCE
        forward: true                    # the server verifies the token again
        remote_jwks:
          http_uri:
            uri: https://idp.example.com/realms/data/protocol/openid-connect/certs
            cluster: idp
            timeout: 2s
          cache_duration: 300s
        claim_to_headers:
        - header_name: x-mcp-subject
          claim_name: sub                # the claim of MCP_JWT_USER_CLAIM
    rules:
    - match: {prefix: /mcp}
      requires: {provider_name: idp}
- name: envoy.filters.http.ratelimit
  typed_config:
    "@type": type.googleapis.com/envoy.extensions.filters.http.ratelimit.v3.RateLimit
    domain: mcp-trino
    timeout: 0.1s
    failure_mode_deny: false             # the rate limit service down: the pods' limits hold
    rate_limit_service:
      transport_api_version: V3
      grpc_service:
        envoy_grpc: {cluster_name: ratelimit}
- name: envoy.filters.http.router
  typed_config:
    "@type": type.googleapis.com/envoy.extensions.filters.http.router.v3.Router

# The route to the server.
routes:
- match: {prefix: /mcp}
  route:
    cluster: mcp-trino
    rate_limits:
    - actions:
      - request_headers: {header_name: x-mcp-subject, descriptor_key: subject}
```

```yaml
# envoyproxy/ratelimit: a descriptor key without a value gives each subject its own limit.
domain: mcp-trino
descriptors:
- key: subject
  rate_limit:
    unit: minute
    requests_per_unit: 900   # for the whole service: tool calls plus MCP's own requests
```

Istio's global rate limiting uses the same filter and service through an `EnvoyFilter`. Kong and
APISIX keep a shared counter in Redis; with either, check that the key is a claim of the verified
token, never a header or a parameter the client can write.

## Requests that never end

A client that sends nothing, or never finishes what it sends, costs the server a connection and
memory, before any token is verified for the first. Three bounds limit it:

- a connection that sent no complete request (its headers) within `MCP_REQUEST_HEADER_SECONDS` (30)
  is closed, on the MCP port and on the health port;
- a request whose body is not received whole within `MCP_REQUEST_BODY_SECONDS` (30) is answered
  `408`, and its connection closed;
- a body larger than any call this server accepts is answered `413`, before it is read when its
  `Content-Length` says so. The bound follows `MCP_MAX_SQL_CHARS`: 12 bytes a character (the most
  JSON takes for one) and a margin, 1.6 MB with the defaults, which `--check` prints. With a tool
  plugin, or an extension that adds tools, it is the MCP SDK's own limit, 4 MiB.

With `MCP_AUTH_REQUIRED=true`, a request without a valid token is refused before its body is read.
These bounds limit how long a client holds a connection, not how many it opens: a client that opens
connections faster than they are closed can still use up the file descriptors of a pod, and the
health port with them. And a verified caller that sends many bodies close to the size limit at
once slows the calls of the others by a second or so, the time to parse them. Limit the connections
and the requests of one address in what stands in front of the server
(the ingress controller, the router, the load balancer), and let only it reach the MCP port
(`networkPolicy` in the chart).

## Audit

Every tool call writes one audit line, keyed by its request id (the `X-Request-Id` of a trusted
proxy, else one the server makes), and so does every request refused
before a tool runs: no token, a token refused (with the reason: expired, another audience, a bad
signature...), a client or a scope an extension refuses, a host, a body or a session the transport
refuses, a call the server's limits refuse, a tool the server does not expose, arguments its
tool does not take, or a call cancelled before its tool ran. Each line says when (`ts`, UTC), from which address, and, for a call, who called, under
which identity Trino ran its queries and with which query ids. No line holds the token, a claim of
a token that was not verified, or the SQL text. The server sends no telemetry to anyone.
[Operations](operations.md#audit-and-logs) gives every field and every reason.

## Verifying a release

Each release signs its images and its Helm chart with cosign, without a key: the signature
certifies that the release workflow of this repository, at the release's tag, produced that
digest, and it is recorded in Sigstore's public transparency log. Each image also carries a
signed SBOM (SPDX) and a signed build provenance (SLSA); the provenance is on GHCR, under the same
digest as on Docker Hub. The Python packages and the chart archive come with a Sigstore bundle
each, attached to the release. Releases up to 0.8.7 carry the provenance and the SBOM, not the
cosign signatures.

The image, its SBOM and its provenance (each command exits non-zero if the check fails):

```bash
VERSION=X.Y.Z            # the release to check
IDENTITY=https://github.com/AKKO-p/akko-mcp-trino/.github/workflows/release.yml@refs/tags/v$VERSION
ISSUER=https://token.actions.githubusercontent.com
IMAGE=docker.io/akkoai/akko-mcp-trino@sha256:...   # the digest of $VERSION or $VERSION-ubi9
cosign verify --certificate-identity "$IDENTITY" --certificate-oidc-issuer "$ISSUER" "$IMAGE"
cosign verify-attestation --type spdxjson --certificate-identity "$IDENTITY" \
  --certificate-oidc-issuer "$ISSUER" "$IMAGE" > /dev/null
cosign verify-attestation --type slsaprovenance1 --certificate-identity "$IDENTITY" \
  --certificate-oidc-issuer "$ISSUER" "ghcr.io/akko-p/akko-mcp-trino@${IMAGE#*@}" > /dev/null
```

The chart, from its OCI repository and from the release:

```bash
CHART=A.B.C              # the chart version of that release (its appVersion is $VERSION)
helm pull oci://ghcr.io/akko-p/charts/akko-mcp-trino --version "$CHART"
cosign verify --certificate-identity "$IDENTITY" --certificate-oidc-issuer "$ISSUER" \
  "ghcr.io/akko-p/charts/akko-mcp-trino:$CHART"
cosign verify-attestation --type slsaprovenance1 --certificate-identity "$IDENTITY" \
  --certificate-oidc-issuer "$ISSUER" "ghcr.io/akko-p/charts/akko-mcp-trino:$CHART" > /dev/null
gh release download "v$VERSION" --repo AKKO-p/akko-mcp-trino --pattern "akko-mcp-trino-$CHART.tgz*"
sha256sum -c "akko-mcp-trino-$CHART.tgz.sha256"
cosign verify-blob --bundle "akko-mcp-trino-$CHART.tgz.sigstore.json" \
  --certificate-identity "$IDENTITY" --certificate-oidc-issuer "$ISSUER" "akko-mcp-trino-$CHART.tgz"
```

A Python package, from the release: `cosign verify-blob --bundle <file>.sigstore.json` with the
same identity and issuer. Without cosign, `gh attestation verify oci://<image> --repo
AKKO-p/akko-mcp-trino` checks the provenance with a GitHub account. Without a GitHub account, the
release also holds the provenance of its Python packages as `provenance.intoto.jsonl` (SLSA
provenance, in-toto DSSE envelopes, one a line).

## Reporting a vulnerability

Report privately, by a GitHub security advisory or by email to **security@akko-ai.com**, as
[SECURITY.md](../../SECURITY.md) says, with its response times. Do not open a public issue.
