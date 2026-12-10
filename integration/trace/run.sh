#!/usr/bin/env bash
# The integration checks of the traceability of 0.10.0: integration/compose.yaml with
# integration/trace/compose.yaml, the servers the checks need, the calls of check.py, the
# lines judged by verify.py, then a search of every output for a token, the password of
# the run and the canaries. Everything it collects stays in TRACE_OUT; everything it starts
# is removed unless KEEP=1. The image is built from this repository when MCP_IMAGE names
# none that exists.
#
#   MCP_IMAGE=akko-mcp-trino:trace integration/trace/run.sh            # every step
#   TRACE_STEPS=line-v2 TRACE_OUT=/tmp/out integration/trace/run.sh     # one step
set -uo pipefail
cd "$(dirname "$0")/.."
export COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-akko-mcp-trino-trace}"
export MCP_IMAGE="${MCP_IMAGE:-akko-mcp-trino:trace}"
export TRACE_STEPS="${TRACE_STEPS:-all}"
export TRACE_OUT="${TRACE_OUT:-$(mktemp -d)}"
mkdir -p "$TRACE_OUT" && chmod 777 "$TRACE_OUT"
secret() { head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n'; }
export MCP_CLIENT_SECRET="$(secret)" INTEGRATION_PASSWORD="$(secret)"
export TRINO_SHARED_SECRET="$(secret)" KEYCLOAK_ADMIN_PASSWORD="$(secret)"
compose() { docker compose -f compose.yaml -f trace/compose.yaml "$@"; }
SERVERS="mcp-jwt mcp-stateful mcp-impersonation mcp-service mcp-service-token mcp-edge"
failed=0
cleanup() {
  if [ "${KEEP:-0}" = "1" ]; then echo "KEEP=1: project $COMPOSE_PROJECT_NAME left running"; return; fi
  compose --profile check down -v --remove-orphans >/dev/null 2>&1
  echo "== project $COMPOSE_PROJECT_NAME removed: $(docker ps -aq --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME" | wc -l | tr -d ' ') containers left"
}
trap cleanup EXIT

if ! docker image inspect "$MCP_IMAGE" >/dev/null 2>&1; then
  echo "== 0. Build $MCP_IMAGE from this repository"
  TRACE_BUILD="${TRACE_BUILD:-$(git -C .. rev-parse HEAD 2>/dev/null)}"
  docker build -q --build-arg BUILD_COMMIT="$TRACE_BUILD" -t "$MCP_IMAGE" .. >/dev/null || exit 1
fi
# The commit the image says it was built from (its server_start line), as verify.py expects it.
export TRACE_BUILD="${TRACE_BUILD:-}"
echo "== 1. Start (project $COMPOSE_PROJECT_NAME, out $TRACE_OUT)"
if ! compose up -d --no-build --wait --wait-timeout 420 keycloak trino $SERVERS; then
  compose ps -a; compose logs --tail 60; exit 1
fi
echo "== 2. Calls"
compose --profile check run --rm --no-deps trace-check >"$TRACE_OUT/check.out" 2>&1 || {
  cat "$TRACE_OUT/check.out"; failed=1; }
echo "== 3. Lines"
# Every server stopped by SIGTERM, as a pod is, so that each log ends with its server_stop;
# then the jwt server started again with another limit, and stopped.
compose stop -t 60 $SERVERS >/dev/null 2>&1
for s in $SERVERS; do compose logs --no-log-prefix "$s" >"$TRACE_OUT/$s.log" 2>&1; done
if [ "$TRACE_STEPS" = "all" ] || [[ ",$TRACE_STEPS," == *,lifecycle,* ]]; then
  TRACE_MAX_ROWS=7 compose up -d --no-build --wait --wait-timeout 120 mcp-jwt >/dev/null 2>&1 \
    || failed=1
  compose stop -t 60 mcp-jwt >/dev/null 2>&1
  compose logs --no-log-prefix mcp-jwt >"$TRACE_OUT/mcp-jwt-restart.log" 2>&1
fi
compose logs --no-log-prefix trino >"$TRACE_OUT/trino.log" 2>&1
compose --profile check run --rm --no-deps --entrypoint python trace-check \
  /integration/trace/verify.py | tee "$TRACE_OUT/verify.out"
[ "${PIPESTATUS[0]}" -eq 0 ] || failed=1
echo "== 4. Nothing secret in any output"
for needle in eyJ "$INTEGRATION_PASSWORD" "$MCP_CLIENT_SECRET" TRACE-CANARY-SQL-7d1f ALGERIA state-canary-3e9a baggage-canary-77d0; do
  case "$needle" in eyJ|TRACE-*|ALGERIA|*-canary-*) shown="$needle" ;; *) shown="a secret of the run" ;; esac
  hits=$(grep -l -- "$needle" "$TRACE_OUT"/mcp-*.log "$TRACE_OUT"/verify.out 2>/dev/null | wc -l | tr -d ' ')
  if [ "$hits" = "0" ]; then echo "  OK    $shown: in no server log"; else
    echo "  FAIL  $shown: in $hits outputs"; failed=1; fi
done
echo "  searched: $(cd "$TRACE_OUT" && ls mcp-*.log verify.out | tr '\n' ' ')"
[ $failed -eq 0 ] && echo "== TRACE OK ==" || { echo "== TRACE FAILED =="; exit 1; }
