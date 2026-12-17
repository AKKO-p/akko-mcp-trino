#!/usr/bin/env bash
# The integration checks of the traceability of 0.10.0: integration/compose.yaml with
# integration/trace/compose.yaml, the servers the checks need, the calls of check.py, what
# Trino kept of them (its HTTP and MySQL event listeners), then, in a second phase, a call
# through each Ranger plugin of Trino; the lines and records judged by verify.py, then a search
# of every output for a token, the password of the run and the canaries. Everything it
# collects stays in TRACE_OUT; everything it starts is removed unless KEEP=1. The image is
# built from this repository when MCP_IMAGE names none that exists.
#
#   MCP_IMAGE=akko-mcp-trino:trace integration/trace/run.sh            # every step
#   TRACE_STEPS=line-v2 TRACE_OUT=/tmp/out integration/trace/run.sh     # one step
#
# The Ranger phase (in every step, or TRACE_STEPS=ranger) needs the Trino plugin of Apache
# Ranger 2.4, built once by ranger/build-v24.sh: RANGER24_PLUGIN names its directory. It
# reads the service definitions of Ranger from GitHub.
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
export TRACE_MYSQL_PASSWORD="$(secret)"
export TRACE_RANGER="$TRACE_OUT/ranger"
compose() { docker compose -f compose.yaml -f trace/compose.yaml "$@"; }
SERVERS="mcp-jwt mcp-stateful mcp-impersonation mcp-service mcp-service-token mcp-edge
  mcp-untrusted mcp-quiet mcp-log-error mcp-log-debug mcp-otel mcp-otel-agent mcp-otel-off"
RANGER_SERVERS="mcp-ranger mcp-ranger24"
wants() { [ "$TRACE_STEPS" = "all" ] || [[ ",$TRACE_STEPS," == *,$1,* ]]; }
failed=0
cleanup() {
  if [ "${KEEP:-0}" = "1" ]; then echo "KEEP=1: project $COMPOSE_PROJECT_NAME left running"; return; fi
  compose --profile check --profile ranger down -v --remove-orphans >/dev/null 2>&1
  echo "== project $COMPOSE_PROJECT_NAME removed: $(docker ps -aq --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME" | wc -l | tr -d ' ') containers left"
}
trap cleanup EXIT

if ! docker image inspect "$MCP_IMAGE" >/dev/null 2>&1; then
  echo "== 0. Build $MCP_IMAGE from this repository"
  TRACE_BUILD="${TRACE_BUILD:-$(git -C .. rev-parse HEAD 2>/dev/null)}"
  docker build -q --build-arg BUILD_COMMIT="$TRACE_BUILD" -t "$MCP_IMAGE" .. >/dev/null || exit 1
fi
# The image with the otel extra, on top of the one above (otel/Dockerfile).
export MCP_OTEL_IMAGE="${MCP_OTEL_IMAGE:-$MCP_IMAGE-otel}"
if ! docker image inspect "$MCP_OTEL_IMAGE" >/dev/null 2>&1; then
  echo "== 0. Build $MCP_OTEL_IMAGE on top of $MCP_IMAGE"
  docker build -q --build-arg BASE="$MCP_IMAGE" -t "$MCP_OTEL_IMAGE" trace/otel >/dev/null || exit 1
fi
# The commit the image says it was built from (its server_start line), as verify.py expects it.
export TRACE_BUILD="${TRACE_BUILD:-}"
echo "== 1. Start (project $COMPOSE_PROJECT_NAME, out $TRACE_OUT)"
compose up -d --no-build jaeger >/dev/null 2>&1 || failed=1
if ! compose up -d --no-build --wait --wait-timeout 420 keycloak trino $SERVERS; then
  compose ps -a; compose logs >"$TRACE_OUT/start-failed.log" 2>&1; tail -60 "$TRACE_OUT/start-failed.log"; exit 1
fi
echo "== 2. Calls"
STEPS_A="$TRACE_STEPS"
[ "$TRACE_STEPS" = "all" ] || STEPS_A="${TRACE_STEPS//ranger/}"
TRACE_STEPS="$STEPS_A" compose --profile check run --rm --no-deps -e TRACE_STEPS="$STEPS_A" \
  trace-check >"$TRACE_OUT/check.out" 2>&1 || { cat "$TRACE_OUT/check.out"; failed=1; }
echo "== 3. Lines, and what Trino kept"
# Every server stopped by SIGTERM, as a pod is, so that each log ends with its server_stop;
# then the jwt server started again with another limit, and stopped.
compose stop -t 60 $SERVERS >/dev/null 2>&1
for s in $SERVERS; do compose logs --no-log-prefix "$s" >"$TRACE_OUT/$s.log" 2>&1; done
if wants lifecycle; then
  TRACE_MAX_ROWS=7 compose up -d --no-build --wait --wait-timeout 120 mcp-jwt >/dev/null 2>&1 \
    || failed=1
  compose stop -t 60 mcp-jwt >/dev/null 2>&1
  compose logs --no-log-prefix mcp-jwt >"$TRACE_OUT/mcp-jwt-restart.log" 2>&1
fi
compose logs --no-log-prefix trino >"$TRACE_OUT/trino.log" 2>&1
# The MySQL event listener's records of the calls, one JSON object per query.
compose exec -T -e MYSQL_PWD="$TRACE_MYSQL_PASSWORD" trace-mysql mysql -utrino trino -N --raw -e \
  "SELECT JSON_OBJECT('query_id', query_id, 'user', user, 'source', source,
     'trace_token', trace_token, 'client_info', client_info,
     'client_tags_json', client_tags_json, 'resource_group_id', resource_group_id,
     'query', query, 'query_state', query_state)
   FROM trino_queries WHERE source = 'trino-mcp' ORDER BY query_id" \
  >"$TRACE_OUT/trino-mysql-queries.jsonl" 2>"$TRACE_OUT/trino-mysql.err" || failed=1

if wants ranger; then
  echo "== 4. Ranger: Trino 484 with its own plugin, Trino 377 with the plugin of Ranger 2.4"
  compose stop -t 30 trino trace-mysql trace-receiver >/dev/null 2>&1
  mkdir -p "$TRACE_RANGER"/native-cache "$TRACE_RANGER"/v24-cache "$TRACE_RANGER"/v24-audit
  chmod 777 "$TRACE_RANGER"/native-cache "$TRACE_RANGER"/v24-cache "$TRACE_RANGER"/v24-audit
  definitions=https://raw.githubusercontent.com/apache/ranger
  path=agents-common/src/main/resources/service-defs/ranger-servicedef-trino.json
  curl -sfo "$TRACE_RANGER/def-2.5.json" "$definitions/release-ranger-2.5.0/$path" \
    && curl -sfo "$TRACE_RANGER/def-2.4.json" "$definitions/release-ranger-2.4.0/$path" \
    && python3 trace/ranger/cache.py "$TRACE_RANGER/def-2.5.json" mcp_trace \
      "$TRACE_RANGER/native-cache/trino_mcp_trace.json" \
    && python3 trace/ranger/cache.py "$TRACE_RANGER/def-2.4.json" mcp_trace \
      "$TRACE_RANGER/v24-cache/trino_mcp_trace.json" || failed=1
  chmod 666 "$TRACE_RANGER"/*-cache/*.json
  # The plugin of Ranger 2.4 reads its two files from its class path: a jar of them, beside it.
  cp -r "${RANGER24_PLUGIN:?the directory ranger/build-v24.sh made}" "$TRACE_RANGER/plugin-ranger"
  python3 -c "import sys, zipfile
with zipfile.ZipFile(sys.argv[1], 'w') as jar:
    for name in sys.argv[2:]:
        jar.write(name, name.rsplit('/', 1)[1])" \
    "$TRACE_RANGER/plugin-ranger/ranger-trino-plugin-impl/ranger-config.jar" \
    trace/ranger/v24/ranger-trino-security.xml trace/ranger/v24/ranger-trino-audit.xml
  if compose --profile ranger up -d --no-build --wait --wait-timeout 420 \
      trino-ranger trino-ranger24 $RANGER_SERVERS; then
    compose --profile check run --rm --no-deps -e TRACE_STEPS=ranger trace-check \
      >"$TRACE_OUT/check-ranger.out" 2>&1 || { cat "$TRACE_OUT/check-ranger.out"; failed=1; }
  else
    compose --profile ranger ps -a; failed=1
  fi
  compose --profile ranger stop -t 60 $RANGER_SERVERS >/dev/null 2>&1
  # The plugin of Ranger 2.4 writes its audit file out when Trino stops.
  compose --profile ranger stop -t 60 trino-ranger trino-ranger24 >/dev/null 2>&1
  for s in $RANGER_SERVERS trino-ranger trino-ranger24; do
    compose --profile ranger logs --no-log-prefix "$s" >"$TRACE_OUT/$s.log" 2>&1
  done
  find "$TRACE_RANGER/v24-audit" -type f -name '*.log' -exec cat {} + \
    >"$TRACE_OUT/ranger24-audit.jsonl" 2>/dev/null
  grep -h '"reqUser"' "$TRACE_OUT/trino-ranger.log" >"$TRACE_OUT/ranger-native-audit.jsonl"
fi

echo "== 5. Judged"
compose --profile check run --rm --no-deps --entrypoint python trace-check \
  /integration/trace/verify.py | tee "$TRACE_OUT/verify.out"
[ "${PIPESTATUS[0]}" -eq 0 ] || failed=1
echo "== 6. Nothing secret in any output"
# The servers' logs hold no token, no secret of the run, no statement and no value read; what
# Trino and Ranger keep, and the traces the collector holds, hold no token and nothing of the
# client's tracestate or baggage (Trino and Ranger keep the statement: that is their job).
SERVER_LOGS=$(ls "$TRACE_OUT"/mcp-*.log "$TRACE_OUT"/verify.out)
TRINO_SIDE=$(ls "$TRACE_OUT"/trino*.log "$TRACE_OUT"/trino-*.jsonl "$TRACE_OUT"/ranger*.jsonl \
  "$TRACE_OUT"/otel-*.json 2>/dev/null)
for needle in eyJ "$INTEGRATION_PASSWORD" "$MCP_CLIENT_SECRET" TRACE-CANARY-SQL-7d1f ALGERIA state-canary-3e9a baggage-canary-77d0; do
  case "$needle" in eyJ|TRACE-*|ALGERIA|*-canary-*) shown="$needle" ;; *) shown="a secret of the run" ;; esac
  hits=$(grep -l -- "$needle" $SERVER_LOGS 2>/dev/null | wc -l | tr -d ' ')
  if [ "$hits" = "0" ]; then echo "  OK    $shown: in no server log"; else
    echo "  FAIL  $shown: in $hits server logs"; failed=1; fi
done
# Trino's statistics hold base64 blobs where the three letters of a token's start can show up by
# chance: on that side a token is searched by its shape, a header, a dot, a payload, a dot.
JWT_SHAPE='eyJ[A-Za-z0-9_-]{8,}[.][A-Za-z0-9_-]{8,}[.]'
for needle in "$JWT_SHAPE" "$INTEGRATION_PASSWORD" "$MCP_CLIENT_SECRET" state-canary-3e9a baggage-canary-77d0; do
  case "$needle" in "$JWT_SHAPE") shown="a token" ;; *-canary-*) shown="$needle" ;; *) shown="a secret of the run" ;; esac
  if [ "$needle" = "$JWT_SHAPE" ]; then
    hits=$(grep -lE -- "$needle" $TRINO_SIDE 2>/dev/null | wc -l | tr -d ' ')
  else
    hits=$(grep -lF -- "$needle" $TRINO_SIDE 2>/dev/null | wc -l | tr -d ' ')
  fi
  if [ "$hits" = "0" ]; then echo "  OK    $shown: nowhere Trino or Ranger keeps it"; else
    echo "  FAIL  $shown: in $hits outputs of Trino or Ranger"; failed=1; fi
done
echo "  searched: $(cd "$TRACE_OUT" && ls mcp-*.log verify.out trino*.log trino-*.jsonl ranger*.jsonl otel-*.json 2>/dev/null | tr '\n' ' ')"
# The audit guide on what the run collected (its SIEM examples, its join as written). It reads
# the Ranger phase too, so it runs with every step only, or when asked by its name.
if [ "$TRACE_STEPS" = "all" ] || [[ ",$TRACE_STEPS," == *,audit-guide,* ]]; then
  echo "== 7. The audit guide"
  TRACE_OUT="$TRACE_OUT" bash trace/audit-guide/run.sh || failed=1
fi
[ $failed -eq 0 ] && echo "== TRACE OK ==" || { echo "== TRACE FAILED =="; exit 1; }
