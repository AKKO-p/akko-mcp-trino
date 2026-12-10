"""The join of the audit guide, replayed as written on what integration/trace/run.sh collected.

    python3 replay.py docs/en/audit.md TRACE_OUT REPLAY_DIR

The ```bash blocks of the guide's section "Joining a call to Trino and Ranger" run one after the
other, unchanged, in an empty folder that holds the three files the guide names, exported from
the run's outputs. The one block that names the person and the call (SUBJECT, REQUEST_ID) gets
the values of each case; nothing else is touched. Three cases: a call and Trino's history (the
MySQL event listener), a call through Trino's own Ranger plugin, one through Apache Ranger 2.4's.
Each block's output is kept in the case's folder, and judged.
"""

import json
import os
import re
import shutil
import subprocess
import sys

GUIDE, TRACE_OUT, REPLAY = sys.argv[1], sys.argv[2], sys.argv[3]
RESULTS: list[tuple[str, bool, str]] = []
VARIABLES = re.compile(r"\ASUBJECT=\S+\nREQUEST_ID=\S+\n\Z")


def check(name: str, ok: bool, detail: object = "") -> None:
    RESULTS.append((name, ok, "" if ok else str(detail)[:600]))


def blocks() -> list[str]:
    text = open(GUIDE, encoding="utf-8").read()
    section = text[text.index("## Joining a call to Trino and Ranger") :]
    section = section[: section.index("\n## ", 1)]
    return re.findall(r"```bash\n(.*?)```", section, re.S)


def jsonl_lines(path: str) -> list[str]:
    """The JSON objects of a log, one a line, whatever the logger put before each."""
    found = []
    for text in open(path, encoding="utf-8", errors="replace"):
        start = text.find("{")
        if start >= 0:
            try:
                json.loads(text[start:])
            except ValueError:
                continue
            found.append(text[start:].rstrip("\n"))
    return found


def audit_lines() -> list[str]:
    found = []
    for name in sorted(os.listdir(TRACE_OUT)):
        if name.startswith("mcp-") and name.endswith(".log"):
            for text in jsonl_lines(os.path.join(TRACE_OUT, name)):
                if json.loads(text).get("logger") == "mcp.audit":
                    found.append(text)
    return found


def run_case(name: str, request_id: str, ranger: str | None) -> dict[int, str]:
    """The guide's blocks in a new empty folder; the output of each, by its index."""
    folder = os.path.join(REPLAY, name)
    shutil.rmtree(folder, ignore_errors=True)
    os.makedirs(folder)
    with open(os.path.join(folder, "audit.jsonl"), "w") as out:
        out.write("\n".join(audit_lines()) + "\n")
    shutil.copy(
        os.path.join(TRACE_OUT, "trino-mysql-queries.jsonl"), folder + "/trino-queries.jsonl"
    )
    with open(os.path.join(folder, "ranger-audit.jsonl"), "w") as out:
        if ranger:
            out.write("\n".join(jsonl_lines(os.path.join(TRACE_OUT, ranger))) + "\n")
    script, outputs = ["set -uo pipefail"], {}
    for index, block in enumerate(blocks()):
        if VARIABLES.match(block):
            block = f"SUBJECT=alice\nREQUEST_ID={request_id}\n"
        script += [f"echo '<<<block {index}>>>'", block]
    with open(os.path.join(folder, "replay.sh"), "w") as out:
        out.write("\n".join(script) + "\n")
    result = subprocess.run(
        ["bash", "replay.sh"], cwd=folder, capture_output=True, text=True, timeout=120
    )
    with open(os.path.join(folder, "replay.out"), "w") as out:
        out.write(result.stdout + result.stderr)
    for part in result.stdout.split("<<<block ")[1:]:
        index, _, text = part.partition(">>>\n")
        outputs[int(index)] = text
    check(f"{name}: every block ran without an error", not result.stderr.strip(), result.stderr)
    return outputs


def objects(text: str) -> list[dict]:
    """The JSON objects a block printed, compact or not."""
    decoder, found, at = json.JSONDecoder(), [], 0
    while (at := text.find("{", at)) >= 0:
        value, end = decoder.raw_decode(text, at)
        found.append(value)
        at = end
    return found


def main() -> int:
    code = blocks()
    check(
        "the guide's join has its blocks, the variables first",
        len(code) >= 8 and bool(VARIABLES.match(code[0])),
        code[:1],
    )
    index = {
        name: i
        for i, b in enumerate(code)
        for name, word in (
            ("calls", 'select(.event == "tool_call" and .subject == $who)'),
            ("refused", 'select(.event == "refused")'),
            ("trino", "--slurpfile call call.json 'select(.query_id as $q"),
            ("digest", "| sha256sum | cut -d' ' -f1\njq -r '.sql_sha256' call.json"),
            ("queryid", 'select(.resType == "queryid"'),
            ("decisions", "SQL_SHA256=$(jq -r '.sql_sha256' call.json)"),
            ("ranger24", "TRINO_USER=$(jq -r '.trino_user' call.json)"),
        )
        if word in b
    }

    # A call, and what Trino's history (the MySQL event listener) kept of it.
    out = run_case("trino", "trace-trino-jwt", None)
    calls = objects(out.get(index["calls"], ""))
    check(
        "trino: step 1 lists alice's calls, this one among them",
        any(c["request_id"] == "trace-trino-jwt" for c in calls),
        calls[:3],
    )
    refused = objects(out.get(index["refused"], ""))
    check("trino: step 1 lists the requests refused before any tool", bool(refused), refused[:2])
    queries = objects(out.get(index["trino"], ""))
    by_id = [q for q in queries if "query_state" in q]
    by_token = [q for q in queries if "client_tags_json" in q]
    check(
        "trino: step 2 finds the call's query by its id, and the same by its trace token",
        len(by_id) == 1
        and by_id[0]["trace_token"] == "trace-trino-jwt"
        and by_id[0]["query_state"] == "FINISHED"
        and [q["query_id"] for q in by_token] == [by_id[0]["query_id"]],
        queries,
    )
    digests = out.get(index["digest"], "").split()
    check(
        "trino: step 2 prints the same digest twice",
        len(digests) == 2 and digests[0] == digests[1],
        digests,
    )

    # Trino's own Ranger plugin: the query's record by its id, the decisions by the digest.
    out = run_case("ranger-native", "trace-trino-ranger", "ranger-native-audit.jsonl")
    record = objects(out.get(index["queryid"], ""))
    check(
        "ranger-native: step 3 finds the query's record, alice, allowed",
        len(record) == 1 and record[0]["reqUser"] == "alice" and record[0]["result"] == 1,
        record,
    )
    decisions = objects(out.get(index["decisions"], ""))
    check(
        "ranger-native: step 3 finds the call's decisions on tpch.tiny.nation by the digest",
        any(d["resource"].startswith("tpch/tiny/nation") for d in decisions)
        and all(d["reqUser"] == "alice" for d in decisions),
        decisions,
    )

    # Apache Ranger 2.4's plugin: the user, the time and the tables.
    out = run_case("ranger-24", "trace-trino-ranger24", "ranger24-audit.jsonl")
    decisions = objects(out.get(index["ranger24"], ""))
    check(
        "ranger-24: step 4 finds the call's decisions by user, time and table",
        bool(decisions)
        and all(
            d["reqUser"] == "alice" and d["resource"].startswith("tpch/tiny/nation")
            for d in decisions
        ),
        decisions,
    )
    failed = 0
    for name, ok, detail in RESULTS:
        print(f"  {'OK  ' if ok else 'FAIL'}  {name}" + (f"\n        {detail}" if detail else ""))
        failed += not ok
    print(f"== {len(RESULTS) - failed} OK, {failed} FAIL")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
