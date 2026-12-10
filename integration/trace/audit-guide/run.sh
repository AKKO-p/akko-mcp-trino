#!/usr/bin/env bash
# The audit guide (docs/en/audit.md), checked on what integration/trace/run.sh collected:
#   1. examples/siem/vector.yaml: its own tests (vector test), then the file on every server log
#      of the run, to ECS and OCSF;
#   2. examples/siem/otel-collector.yaml on the same logs, to OpenTelemetry log records;
#   3. siem.py judges the three outputs against the lines they came from, and OCSF's own class
#      definitions;
#   4. replay.py runs the commands of the guide's join, as written, in empty folders: a call and
#      Trino's history, a call through Trino's own Ranger plugin, one through Apache Ranger 2.4's.
# Needs docker, python3, jq and sha256sum; leaves no container behind.
#
#   TRACE_OUT=/tmp/out integration/trace/audit-guide/run.sh   # TRACE_OUT: what run.sh collected
set -uo pipefail
cd "$(dirname "$0")/../../.."
: "${TRACE_OUT:?the folder integration/trace/run.sh wrote}"
OUT="$TRACE_OUT/audit-guide"
mkdir -p "$OUT/siem" "$OUT/logs" && chmod 777 "$OUT/siem"
VECTOR_IMAGE="${VECTOR_IMAGE:-timberio/vector:0.63.0-debian}"
COLLECTOR_IMAGE="${COLLECTOR_IMAGE:-otel/opentelemetry-collector-contrib:0.141.0}"
NAME="audit-guide-$$"
failed=0
cleanup() { docker rm -f "$NAME-vector" "$NAME-collector" >/dev/null 2>&1; }
trap cleanup EXIT
# The logs of the servers that write JSON lines (mcp-stdio.log holds the client's side too).
cp "$TRACE_OUT"/mcp-*.log "$OUT/logs/"

echo "== 1. Vector: its tests, then the logs of the run"
docker run --rm -v "$PWD/examples/siem:/siem:ro" "$VECTOR_IMAGE" test /siem/vector.yaml \
  >"$OUT/vector-test.out" 2>&1 || failed=1
grep -E "^test " "$OUT/vector-test.out"
docker run -d --name "$NAME-vector" \
  -v "$OUT/logs:/var/log/akko-mcp-trino:ro" -v "$OUT/siem:/var/lib/siem" \
  -v "$PWD/examples/siem:/siem:ro" \
  "$VECTOR_IMAGE" --config /siem/vector.yaml >/dev/null || failed=1
echo "== 2. OpenTelemetry Collector on the same logs"
docker run -d --name "$NAME-collector" -e AUDIT_LOGS='/logs/*.log' -e SIEM_OUT=/out \
  -v "$OUT/logs:/logs:ro" -v "$OUT/siem:/out" -v "$PWD/examples/siem:/siem:ro" \
  "$COLLECTOR_IMAGE" --config /siem/otel-collector.yaml >/dev/null || failed=1
sleep 20
docker stop -t 20 "$NAME-vector" "$NAME-collector" >/dev/null
docker logs "$NAME-vector" >"$OUT/vector.log" 2>&1
docker logs "$NAME-collector" >"$OUT/collector.log" 2>&1

echo "== 3. The outputs, judged"
python3 integration/trace/audit-guide/siem.py "$OUT" | tee "$OUT/siem.out" | grep -v "^  OK"
grep -q "0 FAIL" "$OUT/siem.out" || failed=1
echo "== 4. The guide's join, replayed as written"
python3 integration/trace/audit-guide/replay.py docs/en/audit.md "$TRACE_OUT" "$OUT/replay" \
  | tee "$OUT/replay.out" | grep -v "^  OK"
grep -q "0 FAIL" "$OUT/replay.out" || failed=1
if [ "$failed" = 0 ]; then echo "== AUDIT GUIDE OK =="; else echo "== AUDIT GUIDE FAILED =="; fi
exit "$failed"
