# Audit guide

**English** · [Français](../fr/audit.md)

This page is for whoever audits what agents did through the server: an internal auditor, a
security team, a supervisor's inspector. It says what the trail holds, how to follow a call from
its audit line to the queries Trino ran and to the decisions Ranger took, how to send the trail to
a SIEM in a standard schema, and what each article of the DORA logging requirements finds in it.
The fields themselves are described in [Operations](operations.md#audit-and-logs), and their
schema is [`docs/audit-schema-v2.json`](../audit-schema-v2.json).

## What the trail holds

Each process writes one line a tool call (`tool_call`), one a request refused before any tool
(`refused`), one when it starts (`server_start`) and one when it stops (`server_stop`), on the
`mcp.audit` logger, as JSON with `MCP_LOG_FORMAT=json`. A line never holds a token, a tool's
arguments, a statement's text or a value read: it holds who called, from where, which tool, the
Trino queries it sent (their ids, the digest of the statement), the tables the statement named,
the outcome, the duration, and how to find the call in the client's trace.

| Kept by | What it keeps of a call | Where |
|---|---|---|
| the server | the audit line | the platform's log collector |
| Trino | each query, with the call's `request_id` as its trace token and client tag | an event listener (HTTP, MySQL, Kafka, OpenLineage), `/v1/query` |
| Ranger | each access decision Trino asked for | the plugin's audit destination (Solr, HDFS, a file, a log) |
| the trace backend | the server's spans, under the client's trace (`MCP_OTEL=on`) | the OpenTelemetry backend |

## The questions of an audit

| Question | The audit line | Trino | Ranger |
|---|---|---|---|
| Who? | `subject`, a verified token's | `user` (in `service` mode the server's account, and `subject` in `client_info`) | `reqUser`, as Trino's `user` |
| Through which application? | `client_id`, verified; `mcp_client`, declared | `client_info.client_id` | no |
| From where? | `client_ip` (behind a trusted proxy, its forwarded address) | the server's address, not the caller's | Trino's own plugin: `cliIP`, the server's address |
| When? | `ts` (UTC, milliseconds, the end of the call), `duration_ms` | `created`, `end` | `evtTime` |
| Which tool? | `tool`; never its arguments | `client_tags` `tool=` | no |
| Which queries? | `query_ids` | `query_id`, `trace_token` = `request_id` | Trino's own plugin: a `queryid` record |
| Which statement? | `sql_sha256`, the digest of the text Trino keeps | `query` | Trino's own plugin: `reqData` |
| Which tables? | `tables`, those the statement names | the tables read, views resolved | `resource` of each decision |
| With which outcome? | `ok`, `error` (a code), `rows`, `truncated` | `query_state`, `error_code` | `result`, `policy` |
| Refused before any tool? | `event=refused`, `reason`, `status`; for a tool call, `tool`, `rpc_id` and `trace_id` too | no | no |
| Which configuration ran? | `server_start`: `version`, `build`, `config_sha256`, `trino.user` (the server's own Trino account, if any) | | `policy_version` |
| Which server wrote it? | `server` (`akko-mcp-trino`), on every line | `client_info.app` | no |
| Is the trail complete? | `seq` without a gap for each `instance`, `server_stop.last_seq` | | |

## Joining a call to Trino and Ranger

The commands below need `jq` 1.6 or later and `sha256sum` (on macOS, `shasum -a 256`). They read
three files, one JSON object a line, exported from where each component keeps its records:

| File | What it holds | Exported from |
|---|---|---|
| `audit.jsonl` | the server's audit lines | the log collector, the lines of `mcp.audit` |
| `trino-queries.jsonl` | Trino's history, with `query_id`, `user`, `trace_token`, `client_tags_json`, `query`, `query_state` | an event listener, for example the MySQL one (the query below) |
| `ranger-audit.jsonl` | Ranger's audit records | the plugin's audit destination |

The history of Trino's MySQL event listener, as one JSON object a query:

```sql
SELECT JSON_OBJECT('query_id', query_id, 'user', user, 'source', source,
  'trace_token', trace_token, 'client_info', client_info,
  'client_tags_json', client_tags_json, 'query', query, 'query_state', query_state)
FROM trino_queries WHERE source = 'trino-mcp' ORDER BY query_id;
```

### 1. The calls of a person

The person and the call under audit; each step below reads these two variables.

```bash
SUBJECT=alice
REQUEST_ID=7f3a2c19e0b84d6a9c1e5b2f8d4a6c03
```

The calls of the person, then the line of the call:

```bash
jq -c --arg who "$SUBJECT" 'select(.event == "tool_call" and .subject == $who)
  | {ts, request_id, tool, ok, error, query_ids, tables}' audit.jsonl
jq -c --arg id "$REQUEST_ID" 'select(.request_id == $id)' audit.jsonl > call.json
jq '{ts, subject, client_id, trino_user, tool, ok, error, duration_ms, query_ids, sql_sha256, tables}' call.json
```

A request refused before any tool has a line too, with its reason: at the door, by the server's
limits, for a tool call the server does not take (`unknown_tool`, `invalid_arguments`), and for one
cancelled before its tool ran (`cancelled`):

```bash
jq -c 'select(.event == "refused") | {ts, request_id, reason, status, client_ip}' audit.jsonl
```

### 2. What Trino ran

The queries whose id the line names, and those Trino keeps under the call's trace token:

```bash
jq -c --slurpfile call call.json 'select(.query_id as $q | $call[0].query_ids | index($q))
  | {query_id, user, trace_token, query_state}' trino-queries.jsonl
jq -c --arg id "$REQUEST_ID" 'select(.trace_token == $id) | {query_id, client_tags_json}' trino-queries.jsonl
```

The statement Trino kept is the one the call sent when its digest is the line's `sql_sha256`
(both lines print the same digest):

```bash
QUERY_ID=$(jq -r '.query_ids[-1]' call.json)
jq -j --arg q "$QUERY_ID" 'select(.query_id == $q) | .query' trino-queries.jsonl | sha256sum | cut -d' ' -f1
jq -r '.sql_sha256' call.json
```

### 3. What Ranger decided, with Trino's own plugin

Trino's own Ranger plugin (`access-control.name=ranger`) records the query itself, under its
query id, and each data decision with the statement (`reqData`). The query's record:

```bash
QUERY_ID=$(jq -r '.query_ids[-1]' call.json)
jq -c --arg q "$QUERY_ID" 'select(.resType == "queryid" and .resource == $q)
  | {evtTime, reqUser, access, result, policy, policy_version}' ranger-audit.jsonl
```

The data decisions of the call: those whose statement has the line's digest.

```bash
SQL_SHA256=$(jq -r '.sql_sha256' call.json)
jq -c 'select(.reqData != null)' ranger-audit.jsonl | while IFS= read -r record; do
  digest=$(printf '%s' "$record" | jq -j '.reqData' | sha256sum | cut -d' ' -f1)
  if [ "$digest" = "$SQL_SHA256" ]; then
    printf '%s' "$record" | jq -c '{evtTime, reqUser, resource, resType, action, result, policy}'
  fi
done
```

With `TRINO_SQL_COMMENT=on`, `reqData` also starts with
`/* akko-mcp-trino request_id='<id>' tool='<tool>' */`: the call can be read in the record
itself.

### 4. What Ranger decided, with the plugin of Apache Ranger 2.4

The plugin of Apache Ranger 2.4 (`plugin-trino`) keeps neither the statement nor the query id:
its decisions join a call by the user Trino saw, the time of the call, and its tables. `evtTime`
is in the time zone of Trino's JVM; the commands below take it as UTC.

```bash
TRINO_USER=$(jq -r '.trino_user' call.json)
END=$(jq -r '.ts | sub("\\.[0-9]+Z$"; "Z") | fromdateiso8601 + 1' call.json)
START=$(jq -r --argjson end "$END" '$end - 2 - (.duration_ms / 1000 | ceil)' call.json)
jq -c --arg user "$TRINO_USER" --argjson start "$START" --argjson end "$END" \
  --slurpfile call call.json '
  ($call[0].tables | map(gsub("\\."; "/"))) as $tables
  | select(.reqUser == $user)
  | (.evtTime | sub(" "; "T") | sub("\\.[0-9]+$"; "") + "Z" | fromdateiso8601) as $t
  | select($t >= $start and $t <= $end)
  | select(.resource as $r | any($tables[]; . as $p | $r | startswith($p)))
  | {evtTime, reqUser, resource, resType, action, result, policy}' ranger-audit.jsonl
```

Two calls of the same user on the same tables within the same second are not told apart there:
Trino's history, by its trace token, says which queries each one sent.

### What the join does not say

- **The arguments of a tool.** Never logged; the statement Trino kept, and its digest in the
  line, stand for those of `execute_query` and `explain_query`.
- **The tables read.** `tables` lists the tables the statement names, not those a view reads:
  Trino's event listener (`inputs`) has those.
- **The person, in `service` mode.** Trino and Ranger see the server's account for every caller:
  the line's `subject`, and the `subject` of `client_info` in Trino's history, say who called.
- **What the client declared.** `mcp_client` is what the MCP client said it is, never verified;
  `client_id` is verified.
- **The session, without one.** Over streamable HTTP without a session
  (`MCP_STATELESS_HTTP=true`, the default), `mcp_session` is empty on every line, the `refused`
  line of a tool call included, and so is `mcp_client` for a client of the 2025-11-25 revision,
  which declares itself only in its initialization: such a refusal joins its client by
  `request_id`, `rpc_id`, `trace_id` and `token_id`, never by session.

## Sending the trail to a SIEM

Read the lines as JSON (`MCP_LOG_FORMAT=json`) and keep those of the `mcp.audit` logger. Two
examples do it, each tested on lines the server wrote: [`examples/siem/vector.yaml`](../../examples/siem/vector.yaml)
for Vector, and [`examples/siem/otel-collector.yaml`](../../examples/siem/otel-collector.yaml) for
the OpenTelemetry Collector (contrib).

### The fields in ECS, OCSF and OpenTelemetry

The Vector example writes each line in the Elastic Common Schema (ECS 9.6) and in OCSF 1.10: a
`tool_call` or a `refused` line is an API Activity (`class_uid` 6003; `activity_id` 2, Read, for a
call, since the server only reads; 99, Other, for a refusal), a `server_start` or a `server_stop`
an Application Lifecycle (6002; 3, Start, or 4, Stop). The OpenTelemetry Collector example writes
each line as a log record, its event name `akko_mcp_trino.<event>`, its trace that of the call.
An empty field is left out. A field that no column names keeps its name and its value, under
`akko_mcp_trino.` in ECS and under `unmapped.` in OCSF, and as an attribute in OpenTelemetry:
nothing of a line is lost.

| Line | ECS | OCSF | OpenTelemetry |
|---|---|---|---|
| `ts` | `@timestamp` | `time` (milliseconds), `metadata.original_time` | the record's timestamp |
| `level` | `log.level` | `metadata.log_level` | the record's severity |
| `logger` | `log.logger` | `metadata.log_name` | `logger` |
| `event` | `event.action`; `event.category` and `event.type` | `class_uid`, `activity_id`, `type_uid` | the record's event name |
| `request_id` | `http.request.id` | `api.request.uid` | `akko.mcp_trino.request_id` |
| `tool` | `akko_mcp_trino.tool` | `api.operation` | `gen_ai.tool.name` |
| `subject` | `user.name` | `actor.user.name` | `user.name` |
| `client_id` | `akko_mcp_trino.client_id` | `actor.app_uid` | `client_id` |
| `mcp_client` | `user_agent.original` | `actor.app_name` | `mcp_client` |
| `client_ip` | `client.ip` | `src_endpoint.ip` | `client.address` |
| `ok` | `event.outcome` | `status_id`, `status` | `ok` |
| `error` | `error.code` | `status_code`, `api.response.error` | `error.type` |
| `duration_ms` | `event.duration` (nanoseconds) | `duration` | `duration_ms` |
| `reason` | `event.reason` | `status_detail` | `error.type`, for a refusal |
| `status` | `http.response.status_code` | `status_code`, `api.response.code` | `http.response.status_code` |
| `protocol_version` | `akko_mcp_trino.protocol_version` | `api.version` | `mcp.protocol.version` |
| `rpc_id` | `akko_mcp_trino.rpc_id` | `unmapped.rpc_id` | `jsonrpc.request.id` |
| `mcp_session` | `akko_mcp_trino.mcp_session` | `actor.session.uid` | `mcp_session` |
| `trace_id` | `trace.id` | `trace.uid` | the record's trace id |
| `tables` | `akko_mcp_trino.tables` | `resources` (`type` `table`) | `tables` |
| `seq` | `event.sequence` | `metadata.sequence` | `seq` |
| `instance` | `service.node.name` | `unmapped.instance` | `instance` |
| `version` | `service.version` | `metadata.product.version`, `app.version` | `version` |
| `server` | `service.name` | `metadata.product.name`, `api.service.name` | `server` |

### Vector

```bash
vector --config examples/siem/vector.yaml
vector test examples/siem/vector.yaml
```

The file reads `/var/log/akko-mcp-trino/*.log` and writes `/var/lib/siem/ecs.jsonl` and
`ocsf.jsonl`: change these paths in the file, since Vector does not read environment variables
in its configuration by default. Replace its file sinks with the sink of the SIEM, and its file
source with `kubernetes_logs` on Kubernetes. `vector test` runs the tests at the end
of the file: a call Trino answered, a call Trino refused, a request refused before any tool, a
start.

### OpenTelemetry Collector

```bash
AUDIT_LOGS='/var/log/akko-mcp-trino/*.log' SIEM_OUT=/var/lib/siem \
  otelcol-contrib --config examples/siem/otel-collector.yaml
```

`AUDIT_LOGS` (`/var/log/akko-mcp-trino/*.log`) and `SIEM_OUT` (`/var/lib/siem`) say
what it reads and where it writes `otel-logs.jsonl` (OTLP as JSON). Replace its file exporter
with the exporter of the backend. A record carries the trace of its call: with `MCP_OTEL=on`, a backend that holds the
spans shows the line with them.

## DORA, article 12 of Delegated Regulation (EU) 2024/1774

Article 12 of [Commission Delegated Regulation (EU) 2024/1774](https://eur-lex.europa.eu/eli/reg_del/2024/1774/oj),
taken under Regulation (EU) 2022/2554 (DORA), asks a financial entity for logging procedures. What
the server answers, and what stays the deployment's:

| Point | What it asks, in short | What the server gives | What stays the deployment's |
|---|---|---|---|
| 12(2)(a) | the events to log, their retention, their protection | the events and their fields (this page, [Operations](operations.md#audit-and-logs)), the schema | the retention period, set from the business and security objectives, the reason for each log and the ICT risk assessment; where the lines are stored |
| 12(2)(b) | a level of detail that serves the detection of anomalous activities | a stable reason for each refusal, metrics by tool, outcome and refusal | the SIEM's detection rules |
| 12(2)(c)(i) | logical and physical access control, identity management | each call and each refusal, with `subject`, `client_id`, `trino_user` | the identity provider's own log; physical access, with the hosting |
| 12(2)(c)(iii) | change management | `server_start` (`version`, `build`, `config_sha256`), `mcp_trino_build_info` | the deployment's log (Helm, GitOps) |
| 12(2)(c)(iv) | the activities of the ICT systems | a line a call, joined to Trino's queries and Ranger's decisions | Trino's event listener, kept as long |
| 12(2)(d) | protection against tampering, deletion and unauthorized access | nothing secret in a line; the server stores nothing | write-once storage, the SIEM's access control |
| 12(2)(e) | the detection of a failure of the logging | `seq` without a gap for each `instance`, `server_stop.last_seq`, `mcp_trino_audit_lines_total` | an alert on a gap and on the collector |
| 12(2)(f) | clocks synchronized on a documented reference | `ts` in UTC, in milliseconds | NTP on the nodes, documented |

Article 12 also asks for logs of capacity management (12(2)(c)(ii)) and of network traffic
(12(2)(c)(v)). They come from the platform and the network, not from this server.

Compliance is the deployment's, not a component's: the table says where each answer is.

## Retention and integrity

The server writes its lines to stderr and keeps nothing. How long they are kept, and how they are
protected (write once, hashed or signed storage, access control), are the platform's, by the
organization's policy. Keep the audit lines, Trino's history and Ranger's audit for the same
time: a join needs the three. A gap in `seq` for an `instance`, or a `server_stop` whose
`last_seq` is not the last line's, is a lost line.
