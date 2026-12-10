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
            "jwt",
            none,
            "a header from a peer not trusted: ignored",
        ),
        "trace-context-edge": ("edge", gateway, "the header of a trusted proxy"),
        "trace-context-meta-over-edge": ("edge", client, "_meta before the gateway's header"),
        "trace-context-invalid": ("jwt", none, "an invalid traceparent: ignored"),
        "trace-context-none": ("jwt", none, "no context: none made up"),
    }
    for rid, (server, ids, what) in expected.items():
        calls = [line for line in lines.get(server, []) if line.get("request_id") == rid]
        check(
            f"{rid}: {what}, trace_origin {ids[2] or '(empty)'}",
            len(calls) == 1
            and (calls[0]["trace_id"], calls[0]["parent_span_id"], calls[0]["trace_origin"]) == ids
            and calls[0]["ok"] is True,
            calls,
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
