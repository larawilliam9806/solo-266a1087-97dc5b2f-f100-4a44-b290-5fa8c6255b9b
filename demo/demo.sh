#!/usr/bin/env bash
#
# End-to-end demo of the snapshot-dispatch API.
# Every claim pins an explicit UTC instant via ?at=... so the demo is
# reproducible regardless of when it is run.
#
# Usage:
#   BASE_URL=http://localhost:8000 ./demo.sh
#
# Scenario timeline (UTC), seed sites:
#   ny-fallback  America/New_York  window 01:30-02:30 local
#   eu-fallback  Europe/London     window 01:15-02:15 local
#   sh-fixed     Asia/Shanghai     window 02:00-03:00 local (no DST)
#   ny-skip      America/New_York  window 02:10-02:50 local
set -euo pipefail

BASE_URL="${BASE_URL:-http://localhost:8000}"

say() { printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
req() {
  local method="$1" path="$2"
  shift 2
  printf '\n\033[0;90m$ curl -s -X %s %s%s %s\033[0m\n' \
    "$method" "$BASE_URL" "$path" "$*"
  curl -sS -X "$method" -H 'Content-Type: application/json' "$@" \
    "${BASE_URL}${path}" | python3 -m json.tool 2>/dev/null || true
}

say "0. health + configured sites"
req GET /health
req GET /sites

say "1. Fall-back day 2026-11-01 (New York 02:00 EDT -> 01:00 EST)"
req GET "/sites/1/schedule?local_date=2026-11-01"
# First repeated period: 01:45 EDT == 05:45Z
req POST "/claims?at=2026-11-01T05:45:00Z"
# Second repeated period: 01:45 EST == 06:45Z. Both periods are open,
# but this site already has its one task for local day 2026-11-01.
req POST "/claims?at=2026-11-01T06:45:00Z"

say "2. Spring-forward day 2026-03-08 (02:00 EST -> 03:00 EDT)"
req GET "/sites/4/schedule?local_date=2026-03-08"
# ny-skip's whole window 02:10-02:50 local is skipped: 409, no make-up.
req POST "/claims?at=2026-03-08T12:00:00Z"

say "3. Normal day for the fixed-offset Shanghai site"
# 2026-06-15 02:30 Shanghai == 2026-06-14 18:30Z
req POST "/claims?at=2026-06-14T18:30:00Z"
req POST "/claims?at=2026-06-14T18:45:00Z"

say "4. Operator edits sh-fixed window 02:00-03:00 -> 04:00-05:00"
req PATCH "/sites/3/window" \
  -d '{"window_start":"04:00","window_end":"05:00"}'
# Old window time is dead (and the site already dispatched on 06-15 anyway).
req POST "/claims?at=2026-06-14T18:20:00Z"
# New local day 2026-06-16: 04:30 Shanghai == 2026-06-15 20:30Z -> claimable.
req POST "/claims?at=2026-06-15T20:30:00Z"

say "5. Already-dispatched tasks stay queryable by site + local day"
req GET "/dispatches?site_id=3&local_date=2026-06-15"
req GET "/dispatches"

say "6. Bad input is rejected"
req POST "/claims?at=not-a-timestamp"
req PATCH "/sites/3/window" \
  -d '{"window_start":"23:00","window_end":"01:00"}'

echo
echo "Demo finished. UI docs: ${BASE_URL}/docs"
