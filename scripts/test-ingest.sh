#!/usr/bin/env bash
# Runs the ingest and insights functions' tests against the local
# Supabase stack. Needs `supabase start` running (see README). Starts
# `supabase functions serve` (both functions), logs its output to a temp file (the tests check that no
# payload text reaches it), runs the unit + integration tests, stops serve.
set -euo pipefail
cd "$(dirname "$0")/.."

eval "$(supabase status -o env 2>/dev/null | grep -E '^(API_URL|DB_URL|SERVICE_ROLE_KEY)=')"
export API_URL DB_URL SERVICE_ROLE_KEY
export INGEST_URL="$API_URL/functions/v1/ingest"
export INSIGHTS_URL="$API_URL/functions/v1/insights"
export SERVE_LOG="$(mktemp -t ingest-serve.XXXXXX)"

supabase functions serve >"$SERVE_LOG" 2>&1 &
SERVE_PID=$!
trap 'kill $SERVE_PID 2>/dev/null || true; wait $SERVE_PID 2>/dev/null || true; rm -f "$SERVE_LOG"' EXIT

for _ in $(seq 1 60); do
  if curl -s -o /dev/null -w '%{http_code}' -X POST "$INGEST_URL" | grep -q 401 &&
     curl -s -o /dev/null -w '%{http_code}' "$INSIGHTS_URL" | grep -q 401; then break; fi
  sleep 1
done

python3 -I shared/check_patterns.py
deno test --config deno.json --allow-net --allow-env --allow-read --allow-run supabase/functions/tests/
