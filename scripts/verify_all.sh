#!/usr/bin/env bash
# Reproducible offline verification: tests, CLI, acceptance matrix (temporary DB).
set -euo pipefail
cd "$(dirname "$0")/.."

echo "== CodeAtlas verification =="
python3 --version
python3 -m codeatlas --version

echo "-- Unit + integration + acceptance tests --"
python3 -m unittest discover -s tests -v

echo "-- Static frontend artifacts --"
test -f web/dist/index.html
test -f web/dist/favicon.svg
ls -lh web/dist web/dist/assets | sed -n '1,12p'

echo "-- CLI analyze --"
python3 -m codeatlas analyze examples/dispatch.py --entry keep_effect >/dev/null
python3 -m codeatlas analyze examples/health/state.py --entry update_health >/dev/null
python3 -m codeatlas analyze dispatch.c --entry same_result --json | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d[0]["result"]=="(x * 2)"'

echo "-- Acceptance on a temporary database --"
TMP_DB="$(mktemp -u /tmp/codeatlas-verify-XXXXXX.sqlite3)"
python3 -m codeatlas acceptance --db "$TMP_DB" --verbose
rm -f "$TMP_DB" "$TMP_DB-shm" "$TMP_DB-wal"

echo "All offline verification steps passed."
