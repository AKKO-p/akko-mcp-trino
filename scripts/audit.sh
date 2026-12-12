#!/usr/bin/env bash
# Known vulnerabilities in the locks (pip-audit), the one list of the advisories ignored, each
# with its reason and the date it is reviewed by. Run by CI on every change and by the nightly
# watch (.github/workflows/watch.yml), in an environment installed from requirements/dev.txt.
#
#   bash scripts/audit.sh
set -euo pipefail
cd "$(dirname "$0")/.."

ignored=(
  # orjson 3.13.0, a dependency of the Trino client, has no fixed release (CVE-2026-111182,
  # -111186, -111189, -120506). The server never reads nor writes with it: the Trino client reads
  # with the standard library (trino_client._TrinoJson, and its tests). Remove these once orjson
  # is fixed; review by 2027-01-31 at the latest.
  PYSEC-2026-4403 PYSEC-2026-4404 PYSEC-2026-4405 PYSEC-2026-4406
)
args=()
for id in "${ignored[@]}"; do args+=(--ignore-vuln "$id"); done

pip-audit --disable-pip --require-hashes -r requirements/image.txt -r requirements/build.txt \
  -r requirements/release.txt -r requirements/dev.txt -r requirements/kerberos.txt "${args[@]}"
