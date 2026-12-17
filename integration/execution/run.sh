#!/usr/bin/env bash
# The integration test of how a call runs: /ready never blocks /health, no queue past the bound on
# calls at once (busy), the query and call budgets held on a Trino that never answers, the
# query of a client that leaves cancelled in Trino, the rate limit per caller. Starts a
# disposable Trino, a Trino that accepts and never answers, and three servers, runs check.py
# in the server's image, then removes everything. Needs Docker only.
#
#   integration/execution/run.sh                      # builds the image of this commit
#   SERVER_IMAGE=docker.io/akkoai/akko-mcp-trino:0.8.7 REPORT_ONLY=1 integration/execution/run.sh
#
# A release that predates the guarantees is measured with REPORT_ONLY=1: every check prints
# what it measured, nothing is judged.
set -uo pipefail
cd "$(dirname "$0")/../.."
name="${EXECUTION_PROJECT:-mcp-exec-$$}"
trino_image="${TRINO_IMAGE:-trinodb/trino:484}"
python_image="${PYTHON_IMAGE:-python:3.13-slim}"
image="${SERVER_IMAGE:-$name-server}"
query_budget=10
call_budget=8
ready_timeout=1
rate_burst=5
cleanup() {
  docker rm -f "$name-trino" "$name-frozen-trino" "$name-frozen" "$name-call" "$name-live" \
    "$name-check" >/dev/null 2>&1
  docker network rm "$name" >/dev/null 2>&1
  [ -n "${SERVER_IMAGE:-}" ] || docker rmi "$image" >/dev/null 2>&1
}
trap cleanup EXIT

if [ -z "${SERVER_IMAGE:-}" ]; then
  docker build -q -t "$image" . >/dev/null || exit 1
fi
docker network create "$name" >/dev/null || exit 1
docker run -d --name "$name-trino" --network "$name" -m 2g "$trino_image" >/dev/null || exit 1
docker run -d --name "$name-frozen-trino" --network "$name" \
  -v "$PWD/integration/execution/frozen.py:/frozen.py:ro" "$python_image" python -u /frozen.py \
  >/dev/null || exit 1
for _ in $(seq 1 120); do
  docker logs "$name-trino" 2>&1 | grep -q "SERVER STARTED" && break
  sleep 2
done
docker logs "$name-trino" 2>&1 | grep -q "SERVER STARTED" || { docker logs --tail 40 "$name-trino"; exit 1; }

# Every server: service mode, no door (the proof is about execution, not identity), JSON logs, and
# no limit per caller: every call is one anonymous caller, and the proof is the pod's bound.
server() {  # server <name> <trino host> <settings...>
  local who="$1" host="$2"; shift 2
  local env=(-e TRINO_HOST="$host" -e TRINO_PORT=8080 -e TRINO_HTTP_SCHEME=http
    -e TRINO_IDENTITY_MODE=service -e TRINO_USER=mcp -e TRINO_CATALOG=tpch
    -e MCP_AUTH_ENABLED=false -e MCP_AUTH_REQUIRED=false -e MCP_LOG_FORMAT=json
    -e MCP_MAX_CONCURRENT_CALLS_PER_CALLER=0
    -e MCP_READY_TIMEOUT_SECONDS="$ready_timeout")
  for setting in "$@"; do env+=(-e "$setting"); done
  # The liveness probe of a pod: /health every 5 s, 3 s to answer, 3 failures.
  docker run -d --name "$name-$who" --network "$name" "${env[@]}" \
    --health-cmd 'python -c "import urllib.request; urllib.request.urlopen(\"http://127.0.0.1:3001/health\", timeout=3)"' \
    --health-interval 5s --health-timeout 3s --health-retries 3 "$image" >/dev/null || exit 1
}
server frozen "$name-frozen-trino" TRINO_QUERY_TIMEOUT_SECONDS="$query_budget" MCP_CALL_TIMEOUT_SECONDS=20
server call "$name-frozen-trino" TRINO_QUERY_TIMEOUT_SECONDS=0 MCP_CALL_TIMEOUT_SECONDS="$call_budget"
server live "$name-trino" MCP_RATE_LIMIT_CALLER_PER_MINUTE=60 MCP_RATE_LIMIT_CALLER_BURST="$rate_burst"
sleep 5

docker run --rm --name "$name-check" --network "$name" --entrypoint python \
  -v "$PWD/integration/execution/check.py:/check.py:ro" \
  -e FROZEN_URL="http://$name-frozen:3000/mcp" -e FROZEN_HEALTH="http://$name-frozen:3001" \
  -e CALL_URL="http://$name-call:3000/mcp" \
  -e LIVE_URL="http://$name-live:3000/mcp" -e LIVE_HEALTH="http://$name-live:3001" \
  -e TRINO_HOST="$name-trino" -e QUERY_BUDGET="$query_budget" -e CALL_BUDGET="$call_budget" \
  -e READY_TIMEOUT="$ready_timeout" -e RATE_BURST="$rate_burst" \
  -e REPORT_ONLY="${REPORT_ONLY:-0}" -e SATURATE_CALLS="${SATURATE_CALLS:-45}" \
  "$image" -I /check.py
failed=$?

# The liveness probe never failed three times in a row on the server in front of the frozen
# Trino, and the audit wrote the refusals.
health="$(docker inspect -f '{{.State.Health.Status}} {{.State.Health.FailingStreak}}' "$name-frozen")"
echo "{\"check\": \"liveness_of_the_frozen_server\", \"health\": \"$health\"}"
lines="$(docker logs "$name-frozen" 2>&1; docker logs "$name-live" 2>&1)"
busy="$(grep -c '"event":"refused".*"reason":"busy"' <<<"$lines")"
limited="$(grep -c '"event":"refused".*"reason":"rate_limited"' <<<"$lines")"
cancelled="$(grep -c '"error":"cancelled"' <<<"$lines")"
echo "{\"check\": \"audit_lines\", \"busy\": $busy, \"rate_limited\": $limited, \"cancelled\": $cancelled}"
grep -m1 '"reason":"rate_limited"' <<<"$lines"
grep -m1 '"error":"cancelled"' <<<"$lines"
if [ "${REPORT_ONLY:-0}" != 1 ]; then
  case "$health" in healthy*) echo "PASS liveness_of_the_frozen_server" ;;
    *) echo "FAIL liveness_of_the_frozen_server"; failed=$((failed + 1)) ;; esac
  if [ "$busy" -gt 0 ] && [ "$limited" -gt 0 ] && [ "$cancelled" -ge 2 ]; then echo "PASS audit_lines"
  else echo "FAIL audit_lines"; failed=$((failed + 1)); fi
fi
exit "$failed"
