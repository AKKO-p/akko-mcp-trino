"""How long the server takes to build and write one audit line, in JSON: the budget of the
design is under 50 µs. Runs on any machine with the package installed, without Trino.

    python integration/trace/bench_line.py
"""

import io
import logging
import timeit

from akko_mcp_trino.audit import AuditEvent, LoggingAudit, bind_call, note, reset_call
from akko_mcp_trino.logs import JsonFormatter

QUERY_ID = "20261209_210153_00007_tatyz"


def main() -> None:
    log = logging.getLogger("bench")
    log.propagate = False
    log.setLevel(logging.INFO)
    handler = logging.StreamHandler(io.StringIO())
    handler.setFormatter(JsonFormatter())
    log.addHandler(handler)
    call, token = bind_call("execute_query")
    note(sql="SELECT 1", tables=["tpch.tiny.nation"], rows=25, query_id=QUERY_ID)
    reset_call(token)
    audit = LoggingAudit(log, transport="streamable-http")

    def one() -> None:
        audit.record(
            AuditEvent(
                request_id="r",
                tool="execute_query",
                subject="alice",
                ok=True,
                call=call,
                trino_user="alice",
                query_ids=(QUERY_ID,),
                protocol_version="2025-11-25",
                rpc_id="2",
                **AuditEvent.of_call(call, None),
            )
        )

    count = 20000
    for _ in range(3):
        seconds = timeit.timeit(one, number=count) / count
        print(f"build and write one line, JSON format: {seconds * 1e6:.1f} µs")


if __name__ == "__main__":
    main()
