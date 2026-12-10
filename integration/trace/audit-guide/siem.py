"""What the SIEM examples made of the server's logs, judged against the lines themselves.

    python3 siem.py OUT     # OUT/logs: the logs; OUT/siem: ecs.jsonl, ocsf.jsonl, otel-logs.jsonl

Each audit line must come out once in each output, found by its instance and seq, with the
values the mapping of the audit guide gives, and every field it has kept somewhere. The OCSF
events must hold the attributes their class requires, with values their class allows: the class
definitions are read from the OCSF schema server (schema.ocsf.io).
"""

import glob
import json
import os
import sys
import urllib.request

OUT = sys.argv[1]
RESULTS: list[tuple[str, bool, str]] = []
# Required by a profile (cloud, osint) that the mapping does not apply.
PROFILE_ONLY = {"cloud", "osint"}


def check(name: str, ok: bool, detail: object = "") -> None:
    RESULTS.append((name, ok, "" if ok else str(detail)[:600]))


def lines() -> list[dict]:
    """The audit lines of the logs, once each (a server's log may be collected twice)."""
    found = {}
    for path in sorted(glob.glob(f"{OUT}/logs/*.log")):
        for text in open(path, encoding="utf-8"):
            text = text.strip()
            if text.startswith("{"):
                line = json.loads(text)
                if line.get("logger") == "mcp.audit":
                    found[(line["instance"], line["seq"])] = line
    return list(found.values())


def jsonl(name: str) -> list[dict]:
    path = f"{OUT}/siem/{name}"
    return [json.loads(t) for t in open(path, encoding="utf-8")] if os.path.exists(path) else []


def otel_records() -> list[dict]:
    """The log records of the Collector's file exporter, each with its attributes as a dict."""
    records = []
    for batch in jsonl("otel-logs.jsonl"):
        for resource in batch.get("resourceLogs", []):
            for scope in resource.get("scopeLogs", []):
                for record in scope.get("logRecords", []):
                    attributes = {}
                    for attribute in record.get("attributes", []):
                        value = attribute["value"]
                        attributes[attribute["key"]] = next(iter(value.values()), None)
                    records.append({**record, "attributes": attributes})
    return records


def present(value: object) -> bool:
    return value not in (None, "", [])


def same(a: object, b: object) -> bool:
    """Equal values, whatever JSON made of a whole number (2 or 2.0)."""
    if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool):
        return float(a) == float(b)
    return a == b


def ocsf_class(name: str) -> dict:
    with urllib.request.urlopen(f"https://schema.ocsf.io/api/classes/{name}", timeout=30) as r:
        return json.load(r)


def main() -> int:
    audit = lines()
    ecs = {
        (d.get("service", {}).get("node", {}).get("name"), d["event"]["sequence"]): d
        for d in jsonl("ecs.jsonl")
    }
    ocsf = {
        (d.get("unmapped", {}).get("instance"), d["metadata"]["sequence"]): d
        for d in jsonl("ocsf.jsonl")
    }
    otel = {}
    for record in otel_records():
        a = record["attributes"]
        otel[(a.get("instance"), int(a.get("seq", -1)))] = record
    check(
        f"each output holds every audit line once ({len(audit)} lines)",
        len(audit) > 0 and len(ecs) == len(ocsf) == len(otel) == len(audit),
        (len(audit), len(ecs), len(ocsf), len(otel)),
    )
    classes = {6003: ocsf_class("api_activity"), 6002: ocsf_class("application_lifecycle")}
    wrong_ecs, wrong_ocsf, wrong_otel, lost = [], [], [], []
    for line in audit:
        key = (line["instance"], line["seq"])
        e, o, t = ecs.get(key, {}), ocsf.get(key, {}), otel.get(key, {})
        event = line["event"]
        expect_ecs = {
            "@timestamp": line["ts"],
            "log.level": line["level"],
            "event.action": event,
            "event.category": ["api"] if event in ("tool_call", "refused") else ["process"],
            "user.name": line.get("subject") or None,
            "client.ip": line.get("client_ip") or None,
            "http.request.id": line.get("request_id") or None,
            "trace.id": line.get("trace_id") or None,
            "error.code": line.get("error") or None,
            "event.reason": line.get("reason") or None,
            "service.node.name": line["instance"],
        }
        if event == "tool_call":
            expect_ecs["event.outcome"] = "success" if line["ok"] else "failure"
            expect_ecs["event.duration"] = line["duration_ms"] * 1_000_000
        for path, want in expect_ecs.items():
            got = e
            for part in path.split(".") if path != "@timestamp" else [path]:
                got = got.get(part) if isinstance(got, dict) else None
            if not same(got, want):
                wrong_ecs.append((key, path, got, want))
        api = event in ("tool_call", "refused")
        expect_ocsf = {
            "class_uid": 6003 if api else 6002,
            "metadata.original_time": line["ts"],
            "api.request.uid": line.get("request_id") if api else None,
            "api.operation": (line.get("tool") or event) if api else None,
            "actor.user.name": line.get("subject") or None,
            "actor.app_uid": line.get("client_id") or None,
            "src_endpoint.ip": line.get("client_ip") or None,
            "status_id": (1 if event == "tool_call" and line["ok"] else 2) if api else None,
            "trace.uid": line.get("trace_id") or None,
        }
        for path, want in expect_ocsf.items():
            got = o
            for part in path.split("."):
                got = got.get(part) if isinstance(got, dict) else None
            if not same(got, want):
                wrong_ocsf.append((key, path, got, want))
        definition = classes.get(o.get("class_uid"), {}).get("attributes", {})
        for name, attribute in definition.items():
            if attribute.get("requirement") == "required" and name not in PROFILE_ONLY:
                if name not in o:
                    wrong_ocsf.append((key, "required", name))
            enum = attribute.get("enum")
            if enum and name in o and str(o[name]) not in enum:
                wrong_ocsf.append((key, "enum", name, o[name]))
        a = t.get("attributes", {})
        expect_otel = {
            "eventName": f"akko_mcp_trino.{event}",
            "traceId": line.get("trace_id") or None,
            "severityText": line["level"],
            "user.name": line.get("subject") or None,
            "client.address": line.get("client_ip") or None,
            "gen_ai.tool.name": line.get("tool"),
            "akko.mcp_trino.request_id": line.get("request_id"),
            "error.type": line.get("error") or (line.get("reason") if event == "refused" else None),
        }
        for path, want in expect_otel.items():
            top = path in ("eventName", "traceId", "severityText")
            got = (t.get(path) or None) if top else a.get(path)
            if not same(got, want):
                wrong_otel.append((key, path, got, want))
        # Nothing lost: every field of the line is mapped or kept under its own name.
        for field, value in line.items():
            if not present(value):
                continue
            kept = (
                (
                    same(e.get("akko_mcp_trino", {}).get(field), value)
                    or field
                    in (
                        "ts",
                        "level",
                        "logger",
                        "event",
                        "request_id",
                        "subject",
                        "client_ip",
                        "mcp_client",
                        "ok",
                        "error",
                        "duration_ms",
                        "reason",
                        "status",
                        "trace_id",
                        "seq",
                        "instance",
                        "version",
                    )
                )
                and (
                    same(o.get("unmapped", {}).get(field), value)
                    or field
                    in (
                        "ts",
                        "level",
                        "logger",
                        "event",
                        "request_id",
                        "tool",
                        "subject",
                        "client_id",
                        "mcp_client",
                        "client_ip",
                        "ok",
                        "error",
                        "duration_ms",
                        "reason",
                        "status",
                        "protocol_version",
                        "mcp_session",
                        "trace_id",
                        "tables",
                        "seq",
                        "version",
                    )
                )
                and (field in ("ts", "level") or field in a)
            )
            if not kept:
                lost.append((key, field))
    check("ECS: the values the mapping gives", not wrong_ecs, wrong_ecs[:6])
    check(
        "OCSF: the values the mapping gives, the class's required attributes and enums",
        not wrong_ocsf,
        wrong_ocsf[:6],
    )
    check("OpenTelemetry: the values the mapping gives", not wrong_otel, wrong_otel[:6])
    check("no field of a line lost in any output", not lost, lost[:10])
    text = "".join(open(p, encoding="utf-8").read() for p in glob.glob(f"{OUT}/siem/*"))
    check("no token in any output", "eyJ" not in text)
    failed = 0
    for name, ok, detail in RESULTS:
        print(f"  {'OK  ' if ok else 'FAIL'}  {name}" + (f"\n        {detail}" if detail else ""))
        failed += not ok
    print(f"== {len(RESULTS) - failed} OK, {failed} FAIL")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
