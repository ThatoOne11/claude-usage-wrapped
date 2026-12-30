#!/usr/bin/env bash
# Smoke test of every dashboard tab against the LOCAL Supabase stack.
# Needs `supabase start` running with postgrest, auth, kong and mailpit (see README "Dashboard").
# Run it after `supabase test db` (01_access expects an empty database): it seeds rows, creates two
# local users (owner + other), builds the app with the local URL and anon key, and runs Playwright.
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$(cd .. && pwd)"

eval "$(cd "$ROOT" && supabase status -o env 2>/dev/null | grep -E '^(API_URL|ANON_KEY|SERVICE_ROLE_KEY|MAILPIT_URL)=')"
case "$API_URL" in http://127.0.0.1:*|http://localhost:*) ;; *) echo "refusing: API_URL is not local ($API_URL)" >&2; exit 1 ;; esac
PROJECT_ID="$(sed -n 's/^project_id = "\(.*\)"/\1/p' "$ROOT/supabase/config.toml")"
DB="supabase_db_${PROJECT_ID}"

docker exec -i "$DB" psql -U postgres -v ON_ERROR_STOP=1 -q < e2e/seed.sql

mkuser() {  # local admin API; ignores "already exists"
  curl -s -o /dev/null -X POST "$API_URL/auth/v1/admin/users" \
    -H "apikey: $SERVICE_ROLE_KEY" -H "Authorization: Bearer $SERVICE_ROLE_KEY" -H 'Content-Type: application/json' \
    --data "{\"email\":\"$1\",\"email_confirm\":true}"
}
mkuser owner@dash.test
mkuser other@dash.test
docker exec -i "$DB" psql -U postgres -v ON_ERROR_STOP=1 -q <<'SQL'
delete from private.app_owner;
insert into private.app_owner (user_id) select id from auth.users where email = 'owner@dash.test';
SQL

export VITE_SUPABASE_URL="$API_URL" VITE_SUPABASE_ANON_KEY="$ANON_KEY" SMOKE_API_URL="$API_URL" SMOKE_ANON_KEY="$ANON_KEY" SMOKE_MAILPIT_URL="$MAILPIT_URL"
npm run build
npx playwright test "$@"
