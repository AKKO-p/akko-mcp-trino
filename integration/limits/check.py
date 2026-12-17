"""The integration test of the server's limits, for integration/limits/run.sh.

Runs on the machine that runs Docker, with the standard library only. ``<name>-trino`` is a real
Trino on the network ``<name>``; each check starts the server ``<name>-server`` (service mode,
no door, JSON logs) in a container of the chart's memory limit, publishes its ports on
127.0.0.1, and removes it.

* ``values``: values that Python's types would change come back as Trino means them;
* ``memory``: 32 calls at once with heavy answers, never OOM-killed, every call answered;
* ``stops``: at rest, with a call running and two SIGTERM, with SIGINT; the queries cancelled;
* ``write``: an ``INSERT`` with writes allowed is run once;
* ``readiness``: twenty ``/ready`` in twenty seconds send Trino one ``SELECT 1`` at most.

Each check prints what it measured, one JSON object a line, then ``PASS`` or ``FAIL``; the exit
code is the number of checks that failed.

    check.py <server image> <name> [values|memory|stops|write|readiness ...]
"""

import concurrent.futures
import json
import re
import subprocess
import sys
import time
import urllib.request

IMAGE, NAME = sys.argv[1], sys.argv[2]
CHECKS = sys.argv[3:] or ["values", "memory", "stops", "write", "readiness"]
TRINO, SERVER = f"{NAME}-trino", f"{NAME}-server"
PORT, HEALTH = 18971, 18972
LIMIT_MIB = 768
SLOW = "SELECT sum(length(comment)) FROM tpch.sf1000.lineitem"
failed = 0


def report(check: str, ok: bool, **measured: object) -> None:
    global failed
    print(json.dumps({"check": check, **measured}, ensure_ascii=False), flush=True)
    print(f"{'PASS' if ok else 'FAIL'} {check}", flush=True)
    failed += not ok


def sh(*args: str, check: bool = True, stderr: bool = True) -> str:
    done = subprocess.run(args, capture_output=True, text=True)
    if check and done.returncode:
        raise SystemExit(f"{' '.join(args)}\n{done.stdout}{done.stderr}")
    return (done.stdout + (done.stderr if stderr else "")).strip()


def start(**settings: object) -> None:
    sh("docker", "rm", "-f", SERVER, check=False)
    env = {
        "MCP_TRANSPORT": "streamable-http",
        "MCP_HOST": "0.0.0.0",
        "MCP_PORT": "8000",
        "MCP_HEALTH_PORT": "8001",
        "MCP_AUTH_ENABLED": "false",
        "MCP_AUTH_REQUIRED": "false",
        # Every call here is one anonymous caller: the checks measure the pod's bound.
        "MCP_MAX_CONCURRENT_CALLS_PER_CALLER": "0",
        "MCP_LOG_FORMAT": "json",
        "MCP_ALLOWED_HOSTS": "",
        "TRINO_HOST": TRINO,
        "TRINO_PORT": "8080",
        "TRINO_HTTP_SCHEME": "http",
        "TRINO_IDENTITY_MODE": "service",
        "TRINO_USER": "mcp",
        "TRINO_CATALOG": "tpch",
    }
    env.update({key: str(value) for key, value in settings.items()})
    sh(
        "docker", "run", "-d", "--name", SERVER, "--network", NAME,
        "--memory", f"{LIMIT_MIB}m", "--memory-swap", f"{LIMIT_MIB}m",
        "-p", f"127.0.0.1:{PORT}:8000", "-p", f"127.0.0.1:{HEALTH}:8001",
        *[arg for key, value in env.items() for arg in ("-e", f"{key}={value}")],
        IMAGE,
    )  # fmt: skip
    for _ in range(120):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{HEALTH}/health", timeout=1)
            return
        except OSError:
            time.sleep(0.25)
    raise SystemExit("the server never answered /health\n" + sh("docker", "logs", SERVER)[-3000:])


def call(sql: str, timeout: float = 200) -> tuple[float, str]:
    """The seconds an execute_query took and the text it answered, or the HTTP failure."""
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "execute_query", "arguments": {"sql": sql}},
    }
    request = urllib.request.Request(
        f"http://127.0.0.1:{PORT}/mcp",
        data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
    )
    began = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as answer:
            raw = answer.read().decode()
    except OSError as exc:
        return time.monotonic() - began, f"HTTP {type(exc).__name__}: {exc}"
    event = re.search(r"^data: (\{.*)$", raw, re.M)
    message = json.loads(event[1] if event else raw)
    text = message["result"]["content"][0]["text"] if "result" in message else json.dumps(message)
    return time.monotonic() - began, text


def trino(sql: str) -> str:
    """The last line of what Trino's CLI answers ``sql``, as the administrator."""
    lines = sh(
        "docker", "exec", TRINO, "trino", "--output-format", "TSV", "--execute", sql, stderr=False
    )  # fmt: skip
    return lines.splitlines()[-1] if lines else ""


def running() -> int:
    """The queries of the server's account still running in Trino."""
    return int(
        trino(
            "SELECT count(*) FROM system.runtime.queries "
            "WHERE state NOT IN ('FINISHED', 'FAILED') AND \"user\" = 'mcp'"
        )
    )


VALUES = [
    (
        "SELECT TIMESTAMP '2026-12-11 10:11:12.123456789012' AS t",
        [["2026-12-11T10:11:12.123456789012"]],
    ),
    (
        "SELECT TIMESTAMP '2026-12-11 10:11:12.123456789012 Europe/Paris' AS t",
        [["2026-12-11T10:11:12.123456789012+01:00"]],
    ),
    (
        "SELECT TIME '10:11:12.123456789012' AS t, TIME '10:11:12.123456789012 +14:00' AS tz",
        [["10:11:12.123456789012", "10:11:12.123456789012+14:00"]],
    ),
    (
        "SELECT DATE '-0044-03-15' AS a, DATE '12026-01-01' AS b, "
        "TIMESTAMP '12026-01-01 00:00:00' AS c",
        [["-0044-03-15", "+12026-01-01", "+12026-01-01T00:00:00"]],
    ),
    (
        "SELECT nan() AS n, infinity() AS i, -infinity() AS j, REAL 'NaN' AS r",
        [["NaN", "Infinity", "-Infinity", "NaN"]],
    ),
    (
        "SELECT DECIMAL '99999999999999999999999999999999999999' AS d, "
        "CAST(9007199254740993 AS bigint) AS b, 0.1 AS x",
        [["99999999999999999999999999999999999999", 9007199254740993, "0.1"]],
    ),
    (
        "SELECT NUMBER '123456789012345678901234567890123456789012345.678' AS n, NUMBER 'NaN' AS m",
        [["123456789012345678901234567890123456789012345.678", "NaN"]],
    ),
    ("SELECT MAP(ARRAY[X'00ff', X'10'], ARRAY[1, 2]) AS m", [[{"00ff": 1, "10": 2}]]),
    ("SELECT MAP(ARRAY[ROW(1, 'a')], ARRAY[nan()]) AS m", [[{"[1, a]": "NaN"}]]),
    ("SELECT INTERVAL '1' DAY AS d, INTERVAL '3' MONTH AS m", [["1 00:00:00.000", "0-3"]]),
    (
        "SELECT CAST(ROW(1, DECIMAL '1.10', ARRAY[TIMESTAMP '2026-01-01 00:00:00.000001']) "
        "AS ROW(a int, b decimal(5, 2), c array(timestamp(6)))) AS r",
        [[[1, "1.10", ["2026-01-01T00:00:00.000001"]]]],
    ),
    (
        "SELECT UUID '12151fd2-7586-11e9-8f9e-2a86e4085a59' AS u, IPADDRESS '::1' AS ip, "
        "JSON '{\"a\": 1.0}' AS j, X'deadbeef' AS v, CAST('a' AS char(3)) AS c",
        [["12151fd2-7586-11e9-8f9e-2a86e4085a59", "::1", '{"a":1.0}', "deadbeef", "a  "]],
    ),
    ("SELECT approx_set(1) AS h, ST_Point(1, 2) AS p", [["AgwBAIADRAA=", "POINT (1 2)"]]),
    ("SELECT 1 AS a, 2 AS a, 3", [[1, 2, 3]]),
    ("SELECT chr(128512) AS e, 'é' AS f", [["\U0001f600", "é"]]),
    ("SELECT * FROM (VALUES 1) t(x) WHERE false", []),
    ("SELECT CAST(NULL AS timestamp(12)) AS n, ARRAY[NULL, 1] AS a", [[None, [None, 1]]]),
]


def values() -> None:
    start()
    wrong = []
    for sql, rows in VALUES:
        _, text = call(sql)
        try:
            served = json.loads(text)["rows"]
        except (ValueError, KeyError):
            served = text
        if served != rows:
            wrong.append({"sql": sql, "expected": rows, "served": served})
    report("values", not wrong, checked=len(VALUES), wrong=wrong)


def peak_under(label: str, sql: str, calls: int, rows: int, truncated: bool) -> None:
    start()
    call("SELECT 1")
    with concurrent.futures.ThreadPoolExecutor(calls) as pool:
        answers = list(pool.map(lambda _: call(sql), range(calls)))
    state, trino_state = (
        sh("docker", "inspect", name, "--format", "{{.State.Status}} {{.State.OOMKilled}}")
        for name in (SERVER, TRINO)
    )
    if trino_state != "running false":
        raise SystemExit(f"Trino stopped ({trino_state}): give its container more memory")
    peak = sh("docker", "exec", SERVER, "cat", "/sys/fs/cgroup/memory.peak", check=False)
    peak_mib = round(int(peak) / 2**20) if peak.isdigit() else None
    served = []
    for _, text in answers:
        try:
            answer = json.loads(text)
            served.append(
                (answer["row_count"], answer["truncated"])
                if "row_count" in answer
                else (answer.get("kind"), answer.get("message", "")[:160])
            )
        except ValueError:
            served.append((None, text[:120]))
    ok = state == "running false" and all(s == (rows, truncated) for s in served)
    report(
        f"memory: {label}",
        ok and (peak_mib is None or peak_mib < LIMIT_MIB - 64),
        calls=calls,
        peak_mib=peak_mib,
        limit_mib=LIMIT_MIB,
        state=state,
        seconds=round(max(seconds for seconds, _ in answers), 1),
        unexpected=[s for s in served if s != (rows, truncated)][:3],
    )


def memory() -> None:
    wide = "SELECT rpad('x', {size}, 'y') AS c FROM UNNEST(sequence(1, {rows})) t(i)"
    peak_under("rows of 1 MB", wide.format(size=1_000_000, rows=100), 32, 100, False)
    peak_under("rows of 8 MB", wide.format(size=8_000_000, rows=10), 8, 10, False)
    peak_under(
        "arrays of 10 000 numbers",
        "SELECT sequence(1, 10000) AS a FROM UNNEST(sequence(1, 30)) t(i)",
        32,
        30,
        False,
    )
    nine = ", ".join(f"sequence({i}, {i + 9999}) AS a{i}" for i in range(9))
    peak_under(
        "rows of nine such arrays",
        f"SELECT {nine} FROM UNNEST(sequence(1, 10)) t(i)",
        16,
        10,
        False,
    )
    peak_under("small rows of a fact table", "SELECT * FROM tpch.sf1.lineitem", 32, 100, True)
    time.sleep(3)
    left = running()
    report("memory: no query left in Trino", left == 0, running=left)


def stops() -> None:
    for label, signals, busy, bound in (
        ("at rest, SIGTERM", ["TERM"], False, 10.0),
        ("a call running, two SIGTERM", ["TERM", "TERM"], True, 5.0),
        ("a call running, SIGINT", ["INT"], True, 5.0),
    ):
        start()
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            running_call = pool.submit(call, SLOW, 100) if busy else None
            if busy:
                for _ in range(40):
                    if running():
                        break
                    time.sleep(0.25)
            began = time.monotonic()
            for signal in signals:
                sh("docker", "kill", "-s", signal, SERVER)
                time.sleep(0.5)
            sh("docker", "wait", SERVER)
            seconds = time.monotonic() - began
            if running_call:
                running_call.result()
        logs = sh("docker", "logs", SERVER)
        stopped = sum('"event":"server_stop"' in line for line in logs.splitlines())
        code = sh("docker", "inspect", SERVER, "--format", "{{.State.ExitCode}}")
        time.sleep(2)
        left = running()
        report(
            f"stops: {label}",
            seconds < bound and stopped == 1 and left == 0,
            seconds=round(seconds, 1),
            bound=bound,
            exit_code=int(code),
            server_stop_lines=stopped,
            running_after=left,
        )


def write() -> None:
    trino("CREATE SCHEMA IF NOT EXISTS memory.limits")
    trino("DROP TABLE IF EXISTS memory.limits.t")
    trino("CREATE TABLE memory.limits.t (i bigint)")
    start(TRINO_CATALOG="memory", TRINO_READ_ONLY="false")
    _, text = call("INSERT INTO memory.limits.t SELECT * FROM UNNEST(sequence(1, 1000))")
    rows = int(trino("SELECT count(*) FROM memory.limits.t"))
    trino("DROP TABLE memory.limits.t")
    report("write: an INSERT is run once", rows == 1000, rows=rows, answer=text[:200])


def readiness() -> None:
    start()
    began = trino("SELECT CAST(current_timestamp AS varchar)")
    for _ in range(20):
        urllib.request.urlopen(f"http://127.0.0.1:{HEALTH}/ready", timeout=5).read()
        time.sleep(1)
    probes = int(
        trino(
            "SELECT count(*) FROM system.runtime.queries WHERE \"user\" = 'mcp' "
            f"AND query LIKE 'SELECT 1%' "
            f"AND created >= CAST('{began}' AS timestamp(3) with time zone)"
        )
    )
    report("readiness: Trino left alone", probes <= 1, ready_probes=20, select_1_in_trino=probes)


CHECKS_BY_NAME = {
    "values": values,
    "memory": memory,
    "stops": stops,
    "write": write,
    "readiness": readiness,
}


def main() -> None:
    try:
        for check in CHECKS:
            print(f"== {check}", flush=True)
            CHECKS_BY_NAME[check]()
    finally:
        sh("docker", "rm", "-f", SERVER, check=False)
    sys.exit(failed)


if __name__ == "__main__":
    main()
