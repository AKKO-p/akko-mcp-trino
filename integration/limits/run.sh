#!/usr/bin/env bash
# The integration test of the server's limits, in front of a real Trino: values Trino returns
# exactly as Trino means them, the memory of 32 calls at once in a container of the chart's
# limit (768 MiB), the three ways to stop, a write run once, and readiness probes that leave
# Trino alone. Starts a disposable Trino and, check by check, one server; runs check.py on this
# machine (Python 3, standard library only, and the docker command); then removes everything.
#
#   integration/limits/run.sh                      # builds the image of this commit
#   SERVER_IMAGE=docker.io/akkoai/akko-mcp-trino:0.10.1 integration/limits/run.sh
#   integration/limits/run.sh values stops         # some checks only
set -uo pipefail
cd "$(dirname "$0")/../.."
name="${LIMITS_PROJECT:-mcp-limits-$$}"
trino_image="${TRINO_IMAGE:-trinodb/trino:484}"
image="${SERVER_IMAGE:-$name-server}"
cleanup() {
  docker rm -f "$name-trino" "$name-server" >/dev/null 2>&1
  docker network rm "$name" >/dev/null 2>&1
  [ -n "${SERVER_IMAGE:-}" ] || docker rmi "$image" >/dev/null 2>&1
}
trap cleanup EXIT

if [ -z "${SERVER_IMAGE:-}" ]; then
  docker build -q -t "$image" . >/dev/null || exit 1
fi
docker network create "$name" >/dev/null || exit 1
docker run -d --name "$name-trino" --network "$name" -m 4g -e JAVA_TOOL_OPTIONS=-Xmx2400m \
  "$trino_image" >/dev/null || exit 1
for _ in $(seq 1 120); do
  docker logs "$name-trino" 2>&1 | grep -q "SERVER STARTED" && break
  sleep 2
done
docker logs "$name-trino" 2>&1 | grep -q "SERVER STARTED" || { docker logs --tail 40 "$name-trino"; exit 1; }

python3 -I integration/limits/check.py "$image" "$name" "$@"
