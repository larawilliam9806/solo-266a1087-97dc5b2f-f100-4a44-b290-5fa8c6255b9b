#!/usr/bin/env bash
#
# Concurrency demo: the incident this fix addresses.
#
#   A site's schedule for today is not generated yet.  The duty operator
#   queries the schedule while a backup worker IN ANOTHER PROCESS claims
#   the site's task.  Both share one SQLite file (the compose volume).
#   Before the fix the query could fail (HTTP 500); now both succeed, and
#   the site is still dispatched at most once per local day.
#
# The API container is process #1.  Process #2 is a one-shot python inside
# `docker compose exec` opening the SAME /data/backups.db — a genuinely
# separate OS process on the same SQLite file.
#
# Usage:
#   docker compose up --build -d
#   ./demo/demo_concurrency.sh            # or: demo/demo_concurrency.sh
#
set -euo pipefail

BASE_URL="${BASE_URL:-http://localhost:8000}"
COMPOSE="${COMPOSE:-docker compose}"
SERVICE="${SERVICE:-dispatch-api}"
DB_PATH_IN_CONTAINER="${DB_PATH_IN_CONTAINER:-/data/backups.db}"

say() { printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
json_field() { python3 -c "import sys, json; print(json.load(sys.stdin)$1)"; }

say "0. wait for the API (docker compose up -d)"
for _ in $(seq 1 30); do
  if curl -sf "${BASE_URL}/health" >/dev/null 2>&1; then break; fi
  sleep 1
done
curl -sS "${BASE_URL}/health" | python3 -m json.tool

TODAY="$(date -u +%F)"
STAMP="$(date -u +%H%M%S)"

# Window 00:00-23:59 UTC: claimable at (almost) any wall-clock moment, so the
# demo works whenever it runs.  (At exactly 23:59 UTC the day is over for
# claiming; just re-run a minute later.)
say "1. create two fresh demo sites (UTC window 00:00-23:59)"
RACE_ID=$(curl -sS -X POST "${BASE_URL}/sites" \
  -H 'Content-Type: application/json' \
  -d "{\"code\":\"race-${STAMP}\",\"name\":\"Race vault ${STAMP}\",\"timezone\":\"UTC\",\"window_start\":\"00:00\",\"window_end\":\"23:59\"}" \
  | json_field '["id"]')
STORM_ID=$(curl -sS -X POST "${BASE_URL}/sites" \
  -H 'Content-Type: application/json' \
  -d "{\"code\":\"storm-${STAMP}\",\"name\":\"Storm vault ${STAMP}\",\"timezone\":\"UTC\",\"window_start\":\"00:00\",\"window_end\":\"23:59\"}" \
  | json_field '["id"]')
echo "race site id=${RACE_ID}, storm site id=${STORM_ID}, today=${TODAY}"

say "2. the incident: schedule query (API process) vs claim (second process)"
echo "   today's schedule for site ${RACE_ID} is NOT generated yet;"
echo "   the query and the other process's claim run at the same time."
OUT_QUERY="$(mktemp)" OUT_CLAIM="$(mktemp)"
curl -sS -w '\nHTTP %{http_code}\n' \
  "${BASE_URL}/sites/${RACE_ID}/schedule?local_date=${TODAY}" >"${OUT_QUERY}" &
QPID=$!
$COMPOSE exec -T "${SERVICE}" python -c "
from app.db import Database
from app.service import Service
import json
task = Service(Database('${DB_PATH_IN_CONTAINER}')).claim()
print(json.dumps(task))
" >"${OUT_CLAIM}" &
CPID=$!
wait "${QPID}" "${CPID}"
echo "--- operator query (process 1, via HTTP) ---"
cat "${OUT_QUERY}" | python3 -m json.tool 2>/dev/null || cat "${OUT_QUERY}"
echo "--- backup worker claim (process 2, same SQLite file) ---"
cat "${OUT_CLAIM}" | python3 -m json.tool 2>/dev/null || cat "${OUT_CLAIM}"
rm -f "${OUT_QUERY}" "${OUT_CLAIM}"
echo ">>> both succeeded; before the fix the query could return HTTP 500."

say "3. ten competing claims, two processes: site ${STORM_ID} dispatched once"
for _ in 1 2 3 4 5; do
  curl -sS -o /dev/null -w 'api-process claim -> HTTP %{http_code}\n' \
    -X POST "${BASE_URL}/claims" &
done
$COMPOSE exec -T "${SERVICE}" python -c "
from app.db import Database
from app.service import Service
svc = Service(Database('${DB_PATH_IN_CONTAINER}'))
for _ in range(5):
    task = svc.claim()
    print('worker-process claim ->', task['site_code'] if task else 'nothing left')
" &
wait
echo "--- dispatches for storm site ${STORM_ID} on ${TODAY} (must be exactly 1) ---"
curl -sS "${BASE_URL}/dispatches?site_id=${STORM_ID}&local_date=${TODAY}" \
  | python3 -m json.tool

say "4. operator edits the race site's window; next query shows the new version"
curl -sS -X PATCH "${BASE_URL}/sites/${RACE_ID}/window" \
  -H 'Content-Type: application/json' \
  -d '{"window_start":"12:00","window_end":"13:00"}' | python3 -m json.tool
curl -sS "${BASE_URL}/sites/${RACE_ID}/schedule?local_date=${TODAY}" \
  | python3 -m json.tool

echo
echo "Concurrency demo finished."
