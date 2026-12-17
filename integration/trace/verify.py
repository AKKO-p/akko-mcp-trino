"""Judge the audit lines the servers wrote during check.py. Run by run.sh, after the logs are
collected into /out: each check prints OK or FAIL, the exit code is 1 when one fails, and
/out/lines.json keeps every audit line read, for the record.

    python verify.py
"""

import glob
import hashlib
import json
import os
import re
import sys

import jsonschema

OUT = "/out"
SCHEMA = json.load(open("/docs/audit-schema-v2.json"))
sys.path.insert(0, os.path.dirname(__file__))
from check import (  # noqa: E402
    CANARY_SQL,
    CLIENT_SPAN,
    CLIENT_TRACE,
    GATEWAY_SPAN,
    GATEWAY_TRACE,
)

RESULTS: list[tuple[str, bool, str]] = []
# The span the client of the otel step says its calls come from (check.py, CLIENT_SPAN).
CLIENT_SPAN_ID = "00f067aa0ba902b7"


def check(name: str, ok: bool, detail: object = "") -> None:
    RESULTS.append((name, ok, "" if ok else str(detail)[:400]))


def audit_lines() -> dict[str, list[dict]]:
    """The audit lines of each log of /out, by its server (the file's name)."""
    lines: dict[str, list[dict]] = {}
    for path in sorted(glob.glob(f"{OUT}/mcp-*.log")):
        server = os.path.basename(path)[4:-4]
        for text in open(path, encoding="utf-8"):
            text = text.strip()
            if not text.startswith("{"):
                continue
            line = json.loads(text)
            if line.get("logger") == "mcp.audit":
                lines.setdefault(server, []).append(line)
    return lines


def by_request(lines: dict[str, list[dict]], request_id: str) -> list[dict]:
    return [
        line for each in lines.values() for line in each if line.get("request_id") == request_id
    ]


LIFECYCLE = ("server_start", "server_stop")


def verify_line_v2(lines: dict[str, list[dict]], sent: dict) -> None:
    digest = hashlib.sha256(CANARY_SQL.encode()).hexdigest()
    validator = jsonschema.Draft202012Validator(SCHEMA)
    for server, each in lines.items():
        errors = [e.message for line in each for e in validator.iter_errors(line)]
        check(f"{server}: every line matches docs/audit-schema-v2.json", not errors, errors)
        instances = {line["instance"] for line in each}
        seqs = [line["seq"] for line in each if line["event"] not in LIFECYCLE]
        check(
            f"{server}: one instance, seq 1..{len(seqs)} without a gap, in the order written",
            len(instances) == 1 and seqs == list(range(1, len(seqs) + 1)),
            (instances, seqs),
        )
    expected = {
        "trace-line-jwt-2025": ("jwt", "2025-11-25", "jwt", "alice", "alice", False),
        "trace-line-jwt-2026": ("jwt", "2026-07-28", "jwt", "alice", "alice", False),
        "trace-line-stateful-2025": ("stateful", "2025-11-25", "jwt", "alice", "alice", True),
        "trace-line-impersonation-2025": (
            "impersonation", "2025-11-25", "impersonation", "alice", "alice", False,
        ),
        "trace-line-service-token-2025": (
            "service-token", "2025-11-25", "service", "alice", "mcp-service", False,
        ),
        "trace-line-service-2026": ("service", "2026-07-28", "service", "", "mcp-service", False),
    }  # fmt: skip
    for rid, (server, revision, mode, subject, trino_user, session) in expected.items():
        calls = [line for line in by_request(lines, rid) if line["event"] == "tool_call"]
        check(f"{rid}: two tool_call lines on {server}", len(calls) == 2, calls)
        if len(calls) != 2:
            continue
        query, catalogs = calls
        check(
            f"{rid}: revision {revision}, JSON-RPC ids, transport streamable-http",
            all(c["protocol_version"] == revision for c in calls)
            and all(re.fullmatch(r"\d+", c["rpc_id"]) for c in calls)
            and calls[0]["rpc_id"] != calls[1]["rpc_id"]
            and all(c["transport"] == "streamable-http" for c in calls),
            calls,
        )
        check(
            f"{rid}: {mode} mode, subject {subject or '(none)'}, Trino saw {trino_user}",
            all(
                (c["identity_mode"], c["subject"], c["trino_user"]) == (mode, subject, trino_user)
                for c in calls
            ),
            [(c["identity_mode"], c["subject"], c["trino_user"]) for c in calls],
        )
        check(
            f"{rid}: the token id only with a verified token",
            all(bool(c["token_id"]) == bool(subject) for c in calls),
            [c["token_id"] for c in calls],
        )
        # Trino's rules (integration/trino/rules.json) let alice read tpch, not mcp-service:
        # in service mode Trino refuses the statement, and the line says so by its code.
        allowed = trino_user == "alice"
        check(
            f"{rid}: sql_sha256 = SHA-256 of the statement sent, tables named, "
            + ("25 rows" if allowed else "refused by Trino, no rows"),
            query["sql_sha256"] == digest
            and query["tables"] == ["tpch.tiny.nation"]
            and len(query["query_ids"]) == 1
            and (
                (query["ok"], query["rows"], query["truncated"]) == (True, 25, False)
                if allowed
                else (query["ok"], query["error"], query["rows"])
                == (False, "USER_ERROR:PERMISSION_DENIED", None)
            ),
            query,
        )
        sessions = {c["mcp_session"] for c in calls}
        check(
            f"{rid}: mcp_session "
            + ("one digest of 16 hexadecimal digits" if session else "empty, no session"),
            (len(sessions) == 1 and re.fullmatch(r"[0-9a-f]{16}", sessions.pop() or "") is not None)
            if session
            else sessions == {""},
            [c["mcp_session"] for c in calls],
        )
        check(
            f"{rid}: list_catalogs is a second line, its own digest empty",
            catalogs["tool"] == "list_catalogs" and catalogs["sql_sha256"] != digest,
            catalogs,
        )
    stdio = lines.get("stdio", [])
    calls = [line for line in stdio if line["event"] == "tool_call"]
    check(
        "stdio: two lines, transport stdio, revision 2025-11-25, JSON-RPC ids, no session",
        len(calls) == 2
        and all(
            (c["transport"], c["protocol_version"], c["mcp_session"]) == ("stdio", "2025-11-25", "")
            and re.fullmatch(r"\d+", c["rpc_id"])
            for c in calls
        ),
        calls,
    )
    refused = by_request(lines, "trace-line-refused")
    check(
        "refused: one refused line, missing_token, 401, numbered like the calls",
        [(r["event"], r["reason"], r["status"]) for r in refused]
        == [("refused", "missing_token", 401)]
        and refused[0]["audit_version"] == 2,
        refused,
    )


def verify_trace_context(lines: dict[str, list[dict]], sent: dict) -> None:
    """The trace context: the trace a call's line links to, and where it came from."""
    client = (CLIENT_TRACE, CLIENT_SPAN, "client")
    gateway = (GATEWAY_TRACE, GATEWAY_SPAN, "edge")
    none = ("", "", "")
    expected = {
        "trace-context-meta": ("jwt", client, "the client's _meta"),
        "trace-context-header-untrusted": (
            "untrusted",
            none,
            "a header from a peer not trusted: ignored",
        ),
        "trace-context-edge": ("edge", gateway, "the header of a trusted proxy"),
        "trace-context-meta-over-edge": ("edge", client, "_meta before the gateway's header"),
        "trace-context-invalid": ("jwt", none, "an invalid traceparent: ignored"),
        "trace-context-none": ("jwt", none, "no context: none made up"),
    }
    for rid, (server, ids, what) in expected.items():
        # A server that trusts no proxy made the call's request id: the one it answered with.
        key = sent[rid].get("echoed") if server == "untrusted" else rid
        calls = [line for line in lines.get(server, []) if line.get("request_id") == key]
        check(
            f"{rid}: {what}, trace_origin {ids[2] or '(empty)'}",
            len(calls) == 1
            and (calls[0]["trace_id"], calls[0]["parent_span_id"], calls[0]["trace_origin"]) == ids
            and calls[0]["ok"] is True,
            calls,
        )
    untrusted = sent["trace-context-header-untrusted"]
    check(
        "a server that trusts no proxy makes its own request id, never the client's",
        untrusted.get("echoed", "trace-context-header-untrusted")
        not in ("", "trace-context-header-untrusted")
        and len(untrusted["echoed"]) == 32,
        untrusted,
    )
    meta = sent["trace-context-meta"]["meta_sent"]
    check(
        "the client's injector sent traceparent, tracestate and baggage",
        {"traceparent", "tracestate", "baggage"} <= set(meta),
        meta,
    )
    check(
        "the invalid traceparent counted once in mcp_trino_trace_context_invalid_total",
        sent["trace-context-invalid"]["invalid_counted"] == 1,
        sent["trace-context-invalid"],
    )


def sample(text: str, name: str, **labels: str) -> float:
    """The value of the sample ``name`` with exactly ``labels`` in a /metrics text, else 0."""
    wanted = ",".join(f'{key}="{value}"' for key, value in sorted(labels.items()))
    for line in text.splitlines():
        if line.startswith("#") or " " not in line:
            continue
        key, value = line.rsplit(" ", 1)
        if key.split("{")[0] != name:
            continue
        found = key[len(name) :].strip("{}")
        if ",".join(sorted(found.split(","))) == wanted:
            return float(value)
    return 0.0


# What each server of the metrics step was sent: the outcome each kind of call must end in.
EXPECTED_OUTCOMES = {"ok": "ok", "refused": "error", "timeout": "timeout"}


def verify_metrics_levels(lines: dict[str, list[dict]], sent: dict) -> None:
    """Metrics and levels: what /metrics says of the calls matches the audit lines, call by
    call, labels bounded; the audit is written at ERROR; no level writes a statement or a value
    (step 6 of run.sh)."""
    for server in ("log-error", "log-debug"):
        text = sent[f"metrics-{server}"]["text"]
        mine = lines.get(server, [])
        calls = {line["request_id"]: line for line in mine if line["event"] == "tool_call"}
        plan = {
            rid: one["kind"]
            for rid, one in sent.items()
            if one.get("server") == server and rid.startswith("trace-metrics-")
        }
        counts = {outcome: 0 for outcome in ("ok", "error", "timeout")}
        for kind in plan.values():
            counts[EXPECTED_OUTCOMES[kind]] += 1
        ended = {
            rid: (calls.get(rid, {}).get("ok"), calls.get(rid, {}).get("error")) for rid in plan
        }
        wrong = {
            rid: ended[rid]
            for rid, kind in plan.items()
            if rid not in calls
            or (kind == "ok") != bool(calls[rid]["ok"])
            or (kind == "timeout") != (calls[rid]["error"] == "CallTimeout")
        }
        check(
            f"metrics {server}: {len(plan)} calls, each audited and ended as sent ({counts['ok']} "
            f"ok, {counts['error']} refused by Trino, {counts['timeout']} timed out)",
            len(calls) == len(plan) and not wrong,
            wrong or len(calls),
        )
        check(
            f"metrics {server}: tool_calls_total by tool and outcome = the audit lines",
            all(
                sample(text, "mcp_trino_tool_calls_total", tool="execute_query", outcome=outcome)
                == count
                for outcome, count in counts.items()
            ),
            [line for line in text.splitlines() if "tool_calls_total{" in line],
        )
        check(
            f"metrics {server}: audit_lines_total counts the start and the calls written",
            sample(text, "mcp_trino_audit_lines_total", event="server_start") == 1
            and sample(text, "mcp_trino_audit_lines_total", event="tool_call") == len(plan)
            and sample(text, "mcp_trino_audit_write_failures_total") == 0,
            [line for line in text.splitlines() if "audit_" in line and not line.startswith("#")],
        )
        check(
            f"metrics {server}: build_info names the version, the mode and the transport",
            any(
                line.startswith("mcp_trino_build_info{")
                and 'identity_mode="jwt"' in line
                and 'transport="streamable-http"' in line
                for line in text.splitlines()
            ),
            [line for line in text.splitlines() if "build_info" in line],
        )
        check(
            f"metrics {server}: no label names a caller, an application or a table",
            not any(word in text for word in ('subject="', 'client_id="', 'table="', "alice")),
            "",
        )
        duration = "mcp_trino_tool_call_duration_seconds"
        slow = sample(text, f"{duration}_bucket", tool="execute_query", le="+Inf") - sample(
            text, f"{duration}_bucket", tool="execute_query", le="2.0"
        )
        check(
            f"metrics {server}: duration observed for each call, the timed out ones past 2 s",
            sample(text, f"{duration}_count", tool="execute_query") == len(plan)
            and slow == counts["timeout"],
            [line for line in text.splitlines() if line.startswith(f"{duration}_bucket")],
        )
    technical = [
        text
        for text in open(f"{OUT}/mcp-log-error.log", encoding="utf-8")
        if '"level":"INFO"' in text and '"logger":"mcp.audit"' not in text
    ]
    check(
        "metrics log-error: no technical INFO line, every audit line", not technical, technical[:2]
    )


def jaeger_spans(rid: str) -> list[dict]:
    """The spans of the trace a call of the otel step belongs to, each with its service name and
    its tags as a dict."""
    path = f"{OUT}/otel-{rid}.json"
    trace = json.load(open(path)) if os.path.exists(path) else {}
    processes = trace.get("processes", {})
    spans = []
    for span in trace.get("spans", []):
        spans.append(
            {
                **span,
                "service": processes.get(span.get("processID"), {}).get("serviceName", ""),
                "tagged": {tag["key"]: tag["value"] for tag in span.get("tags", [])},
            }
        )
    return spans


def verify_otel(lines: dict[str, list[dict]], sent: dict) -> None:
    """MCP_OTEL: on, one trace from the client's span to Trino's query, the server's spans
    named and described as the conventions say, without a message, a statement or a person;
    under an agent that installs an SDK, on sends the same and off sends nothing."""
    secrets = ("TRACE-CANARY-SQL-7d1f", "ALGERIA", "alice", "eyJ", "Access Denied")
    for rid, service in (
        ("trace-otel-on", "akko-mcp-trino"),
        ("trace-otel-agent", "akko-mcp-trino-agent"),
    ):
        server = sent[rid]["server"]
        line = (by_request(lines, rid) or [{}])[0]
        spans = jaeger_spans(rid)
        ours = [span for span in spans if span["service"] == service]
        call = [span for span in ours if span["operationName"] == "tools/call execute_query"]
        query = [span for span in ours if span["operationName"] == "SELECT tpch.tiny.nation"]
        check(
            f"otel {server}: the call is one SERVER span over one CLIENT span, under the client's",
            len(call) == 1
            and len(query) == 1
            and call[0]["tagged"].get("span.kind") == "server"
            and query[0]["tagged"].get("span.kind") == "client"
            and any(ref["spanID"] == CLIENT_SPAN_ID for ref in call[0].get("references", []))
            and any(ref["spanID"] == call[0]["spanID"] for ref in query[0].get("references", [])),
            [(s["service"], s["operationName"], s.get("references")) for s in spans][:8],
        )
        if not (call and query):
            continue
        tags, qtags = call[0]["tagged"], query[0]["tagged"]
        check(
            f"otel {server}: the server span names the call as the audit line does",
            tags.get("mcp.method.name") == "tools/call"
            and tags.get("gen_ai.operation.name") == "execute_tool"
            and tags.get("gen_ai.tool.name") == "execute_query"
            and tags.get("jsonrpc.request.id") == line.get("rpc_id")
            and tags.get("akko.mcp_trino.request_id") == rid
            and tags.get("akko.mcp_trino.identity_mode") == "jwt"
            and tags.get("network.transport") == "tcp",
            tags,
        )
        query_ids = line.get("query_ids") or [""]
        check(
            f"otel {server}: the query span names Trino's query, its rows, its table",
            qtags.get("db.system.name") == "trino"
            and qtags.get("db.namespace") == "tpch"
            and qtags.get("db.operation.name") == "SELECT"
            and qtags.get("db.collection.name") == "tpch.tiny.nation"
            and qtags.get("trino.query_id") == query_ids[-1]
            and qtags.get("db.response.returned_rows") == line.get("rows"),
            qtags,
        )
        by_id = {span["spanID"]: span for span in spans}

        def ancestors(span: dict) -> list[str]:
            chain = []
            while span.get("references") and len(chain) < 64:
                chain.append(span["references"][0]["spanID"])
                span = by_id.get(chain[-1], {})
            return chain

        trino_query = [
            span
            for span in spans
            if span["service"] == "trino"
            and span["operationName"] == "query"
            and span["tagged"].get("trino.query_id") == query_ids[-1]
        ]
        check(
            f"otel {server}: Trino's query span, with the same trino.query_id, is under the "
            "query span",
            len(trino_query) == 1
            and ancestors(trino_query[0])[:3]
            == [ancestors(trino_query[0])[0], query[0]["spanID"], call[0]["spanID"]]
            and by_id[ancestors(trino_query[0])[0]]["service"] == "trino",
            [(s["operationName"], ancestors(s)[:3]) for s in trino_query],
        )
        text = json.dumps(ours)
        check(
            f"otel {server}: no statement, value, person, token or message in the server's spans",
            not any(word in text for word in secrets)
            and "db.query.text" not in text
            and not any(span.get("logs") for span in ours),
            [w for w in secrets if w in text],
        )
    refused = jaeger_spans("trace-otel-on-refused")
    call = [s for s in refused if s["operationName"] == "tools/call execute_query"]
    query = [
        s
        for s in refused
        if s["service"] == "akko-mcp-trino" and s["tagged"].get("span.kind") == "client"
    ]
    line = (by_request(lines, "trace-otel-on-refused") or [{}])[0]
    check(
        "otel otel: a call Trino refuses, its codes and no message",
        len(call) == 1
        and len(query) == 1
        and call[0]["tagged"].get("error.type") == line.get("error")
        and query[0]["tagged"].get("error.type") == "PERMISSION_DENIED"
        and all(s["tagged"].get("otel.status_code") == "ERROR" for s in call + query)
        and not any("otel.status_description" in s["tagged"] for s in call + query)
        and not any(s.get("logs") for s in call + query)
        and not any(word in json.dumps(call + query) for word in secrets),
        [(s["operationName"], s["tagged"]) for s in call + query],
    )
    off = jaeger_spans("trace-otel-off")
    services = sent.get("otel-services", {}).get("services") or []
    off_line = (by_request(lines, "trace-otel-off") or [{}])[0]
    check(
        "otel otel-off: under an agent that installs an SDK, MCP_OTEL=off sends no span",
        not off
        and "akko-mcp-trino" in services
        and "akko-mcp-trino-off" not in services
        and off_line.get("ok") is True,
        (len(off), services),
    )
    starts = {
        server: next((one.get("otel") for one in mine if one.get("event") == "server_start"), None)
        for server, mine in lines.items()
        if server in ("otel", "otel-agent", "otel-off", "jwt")
    }
    check(
        "otel: server_start says otel",
        starts == {"otel": "on", "otel-agent": "on", "otel-off": "off", "jwt": "off"},
        starts,
    )


def verify_lifecycle(lines: dict[str, list[dict]]) -> None:
    """Every server's log opens with server_start (seq 0) and ends with server_stop, which
    counts what came between; a limit changed changes config_sha256, a secret never shows."""
    build = os.environ.get("TRACE_BUILD", "")
    secrets = [os.environ.get(name, "") for name in ("INTEGRATION_PASSWORD",)]
    starts = {}
    for server, each in lines.items():
        start, stop = each[0], each[-1]
        between = each[1:-1]
        expected_reason = "stdin_closed" if server == "stdio" else "signal"
        check(
            f"{server}: server_start first, seq 0, build {build[:12] or '(none)'}",
            (start["event"], start["seq"], start["build"]) == ("server_start", 0, build)
            and len(start["config_sha256"]) == 64,
            start,
        )
        check(
            f"{server}: server_stop last, {expected_reason}, counts the calls and the last seq",
            stop["event"] == "server_stop"
            and stop["reason"] == expected_reason
            and stop["calls"] == sum(line["event"] == "tool_call" for line in between)
            and stop["last_seq"] == (between[-1]["seq"] if between else 0)
            and stop["seq"] == stop["last_seq"] + 1
            and stop["instance"] == start["instance"],
            stop,
        )
        check(
            f"{server}: no secret of the run in its start line",
            not any(value and value in json.dumps(start) for value in secrets),
        )
        starts[server] = start
    if "jwt" in starts and "jwt-restart" in starts:
        first, second = starts["jwt"], starts["jwt-restart"]
        check(
            "jwt restarted with TRINO_MAX_ROWS=7: another instance, another config_sha256",
            first["instance"] != second["instance"]
            and (first["limits"]["max_rows"], second["limits"]["max_rows"]) == (100, 7)
            and first["config_sha256"] != second["config_sha256"],
            (first, second),
        )
    if "jwt" in starts and "stateful" in starts:
        check(
            "jwt and stateful differ by one setting: their config_sha256 differ",
            starts["jwt"]["config_sha256"] != starts["stateful"]["config_sha256"],
        )


def trino_events() -> dict[str, list[dict]]:
    """What Trino kept of each query of the checks, by its trace token: the HTTP event
    listener's completed events, and the MySQL event listener's rows."""
    kept: dict[str, list[dict]] = {"http": [], "mysql": []}
    for path, name in (("trino-http-events.jsonl", "http"), ("trino-mysql-queries.jsonl", "mysql")):
        if os.path.exists(f"{OUT}/{path}"):
            kept[name] = [json.loads(text) for text in open(f"{OUT}/{path}") if text.strip()]
    return kept


def http_view(event: dict) -> dict:
    """The fields of a completed event of the HTTP listener the checks read."""
    meta, context = event.get("metadata", {}), event.get("context", {})
    return {
        "query_id": meta.get("queryId"),
        "query": meta.get("query"),
        "state": meta.get("queryState"),
        "user": context.get("user"),
        "trace_token": context.get("traceToken") or "",
        "client_info": context.get("clientInfo") or "",
        "client_tags": sorted(context.get("clientTags") or []),
        "resource_group": ".".join(context.get("resourceGroupId") or []),
    }


def mysql_view(row: dict) -> dict:
    """The same fields, from a row of the MySQL listener."""
    group = row.get("resource_group_id") or ""
    try:
        group = ".".join(json.loads(group))
    except ValueError:
        pass
    return {
        "query_id": row.get("query_id"),
        "query": row.get("query"),
        "state": row.get("query_state"),
        "user": row.get("user"),
        "trace_token": row.get("trace_token") or "",
        "client_info": row.get("client_info") or "",
        "client_tags": sorted(json.loads(row.get("client_tags_json") or "[]")),
        "resource_group": group,
    }


def verify_trino_receives(lines: dict[str, list[dict]]) -> None:
    """Trino keeps, for each query of a call, the request_id as trace token, the client info,
    the tags, in the resource group the tags select; nothing of it with everything off."""
    kept = trino_events()
    views = {
        "http": [http_view(e) for e in kept["http"] if "metadata" in e],
        "mysql": [mysql_view(r) for r in kept["mysql"]],
    }
    with open(f"{OUT}/trino-kept.json", "w") as out:
        json.dump(views, out, indent=1)
    for listener, rows in views.items():
        check(
            f"trino {listener}: the listener kept the queries of the checks",
            len(rows) > 0,
            rows[:2],
        )
        for rid, mode in (("trace-trino-jwt", "jwt"), ("trace-trino-service-token", "service")):
            line = (by_request(lines, rid) or [{}])[0]
            mine = [r for r in rows if r["trace_token"] == rid]
            ids = {r["query_id"] for r in mine}
            check(
                f"trino {listener} {mode}: trace token = request_id, the line's query_ids found",
                bool(mine) and set(line.get("query_ids", ())) <= ids,
                (line.get("query_ids"), ids),
            )
            for r in mine:
                info = json.loads(r["client_info"] or "{}")
                check(
                    f"trino {listener} {mode}: client info names the call",
                    info.get("app") == "akko-mcp-trino"
                    and info.get("request_id") == rid
                    and info.get("tool") == "execute_query"
                    and len(r["client_info"].encode()) <= 1024,
                    r["client_info"],
                )
                check(
                    f"trino {listener} {mode}: subject in the client info in service mode only",
                    ("subject" in info) == (mode == "service")
                    and info.get("subject", line.get("subject")) == line.get("subject"),
                    (info, line.get("subject")),
                )
                check(
                    f"trino {listener} {mode}: tags request_id and tool, group of the tool",
                    {f"request_id={rid}", "tool=execute_query"} <= set(r["client_tags"])
                    and r["resource_group"] == "global.agents",
                    (r["client_tags"], r["resource_group"]),
                )
                check(
                    f"trino {listener} {mode}: the statement unchanged (comment off), its digest",
                    r["query"] == CANARY_SQL
                    and line.get("sql_sha256") == hashlib.sha256(r["query"].encode()).hexdigest(),
                    r["query"],
                )
        jwt = [r for r in rows if r["trace_token"] == "trace-trino-jwt"]
        check(
            f"trino {listener}: the client's trace_id in the client info",
            bool(jwt) and json.loads(jwt[0]["client_info"]).get("trace_id") == CLIENT_TRACE,
            jwt[:1],
        )
        quiet = (by_request(lines, "trace-trino-quiet") or [{}])[0]
        mine = [r for r in rows if r["query_id"] in set(quiet.get("query_ids", ()))]
        check(
            f"trino {listener} off: no trace token, no client info, no tags, other group",
            bool(mine)
            and all(
                not r["trace_token"]
                and not r["client_info"]
                and not r["client_tags"]
                and r["resource_group"] == "global.other"
                for r in mine
            ),
            mine,
        )


def ranger_records(path: str) -> list[dict]:
    """The audit records of a Ranger plugin: one JSON object per line, wherever it starts."""
    records = []
    if os.path.exists(path):
        for text in open(path, encoding="utf-8", errors="replace"):
            start = text.find("{")
            if start >= 0:
                try:
                    records.append(json.loads(text[start:]))
                except ValueError:
                    pass
    return records


def verify_ranger(lines: dict[str, list[dict]]) -> None:
    """The Ranger phase: what each plugin's audit keeps of a call, the comment on."""
    found = {}
    for name, rid, path in (
        ("native", "trace-trino-ranger", "ranger-native-audit.jsonl"),
        ("2.4", "trace-trino-ranger24", "ranger24-audit.jsonl"),
    ):
        line = (by_request(lines, rid) or [{}])[0]
        records = [r for r in ranger_records(f"{OUT}/{path}") if r.get("reqUser") == "alice"]
        comment = f"request_id='{rid}'"
        head = f"/* akko-mcp-trino request_id='{rid}' tool='execute_query' */"
        tables = [r for r in records if "nation" in str(r.get("resource", ""))]
        found[name] = {
            "records": len(records),
            "keys": sorted({k for r in records for k in r}),
            "table_record": tables[0] if tables else None,
            "comment_in_reqData": any(comment in str(r.get("reqData", "")) for r in records),
            "query_id_in_record": any(
                q in json.dumps(r) for r in records for q in line.get("query_ids", ())
            ),
        }
        check(f"trino ranger {name}: the call ran, alice's decisions audited", bool(tables), line)
        check(
            f"trino ranger {name}: the line's digest is that of the commented text",
            line.get("sql_sha256") == hashlib.sha256(f"{head} {CANARY_SQL}".encode()).hexdigest(),
            line.get("sql_sha256"),
        )
    with open(f"{OUT}/ranger-found.json", "w") as out:
        json.dump(found, out, indent=1)
    for name, seen in found.items():
        record = seen["table_record"] or {}
        print(
            f"  ranger {name}: {seen['records']} records of alice; fields {seen['keys']}; "
            f"comment in reqData: {seen['comment_in_reqData']}; "
            f"query id in a record: {seen['query_id_in_record']}; "
            f"cliType {record.get('cliType')!r}, cliIP {record.get('cliIP')!r}"
        )


def main() -> int:
    lines = audit_lines()
    sent = json.load(open(f"{OUT}/sent.json"))
    with open(f"{OUT}/lines.json", "w") as out:
        json.dump(lines, out, indent=1)
    steps = os.environ.get("TRACE_STEPS", "all")
    if steps == "all" or "line-v2" in steps:
        verify_line_v2(lines, sent)
    if steps == "all" or "trace-context" in steps:
        verify_trace_context(lines, sent)
    if steps == "all" or "trino-receives" in steps:
        verify_trino_receives(lines)
    if steps == "all" or "metrics-levels" in steps:
        verify_metrics_levels(lines, sent)
    if steps == "all" or "otel" in steps:
        verify_otel(lines, sent)
    if steps == "all" or "ranger" in steps:
        verify_ranger(lines)
    if steps == "all" or "lifecycle" in steps:
        verify_lifecycle(lines)
    if "perf" in steps:
        print(f"  perf: {json.dumps(sent['perf'])}")
    failed = 0
    for name, ok, detail in RESULTS:
        print(f"  {'OK  ' if ok else 'FAIL'}  {name}" + (f"\n        {detail}" if detail else ""))
        failed += not ok
    print(f"== {len(RESULTS) - failed} OK, {failed} FAIL")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
