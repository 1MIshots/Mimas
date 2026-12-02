#!/bin/bash
# Rehearsal of docs/runbooks/database-roles.md on the test VPS (A2 step 2):
# an A1-style installation (one role) built from main, a pg_dump copy of it,
# then the move to two roles on the copy only. Secrets stay in files 600 in a
# temporary directory and are never printed. Everything is removed at the end.
# Needs: sudo -u postgres, Go, curl, openssl, python3; a group role mimas_app.
# Usage: rehearse-a1-roles.sh <checkout of main> <checkout of the new version>
set -euo pipefail
OLD_SRC=$1
NEW_SRC=$2
export PATH=$HOME/.local/go/bin:$PATH
W=$(mktemp -d /tmp/mimas-a1r-XXXXXX)
chmod 700 "$W"
OLD_ROLE=mimas_a1r_old
APP_ROLE=mimas_a1r_app
LIVE=mimas_a1r_live
COPY=mimas_a1r_copy
PORT=18431
DUMP=/root/mimas-a1r-before-roles.dump
psql_pg() { sudo -n -u postgres psql -v ON_ERROR_STOP=1 -Atq "$@"; }
cleanup() {
  set +e
  [ -n "${SERVE_PID:-}" ] && kill "$SERVE_PID" 2>/dev/null && wait "$SERVE_PID" 2>/dev/null
  psql_pg -c "DROP DATABASE IF EXISTS $LIVE WITH (FORCE)" -c "DROP DATABASE IF EXISTS $COPY WITH (FORCE)" \
    -c "DROP ROLE IF EXISTS $APP_ROLE" -c "DROP ROLE IF EXISTS $OLD_ROLE" >/dev/null
  rm -rf "$W"
  sudo -n rm -f "$DUMP"
  echo "cleanup: databases, roles, the copy in /root and the temporary directory removed"
}
trap cleanup EXIT
step() { echo "== $*"; }

secret() { openssl rand -hex 24; }
url_file() { # file role password database
  umask 077
  echo "postgres://$2:$3@127.0.0.1:5432/$4" > "$1"
}
wait_ready() {
  for _ in $(seq 100); do
    curl -fsS "http://127.0.0.1:$PORT/readyz" >/dev/null 2>&1 && return 0
    if ! kill -0 "$SERVE_PID" 2>/dev/null; then return 1; fi
    sleep 0.2
  done
  return 1
}
stop_serve() { kill "$SERVE_PID"; wait "$SERVE_PID" || true; SERVE_PID=; }
api() { # method path token body
  local args=(-sS -o "$W/out.json" -w '%{http_code}' -X "$1" "http://127.0.0.1:$PORT$2" -H 'Content-Type: application/json')
  if [ -n "$3" ]; then args+=(-H "Authorization: Bearer $3"); fi
  if [ -n "${4:-}" ]; then args+=(--data "$4"); fi
  curl "${args[@]}"
}
expect() { # status label method path token [body]
  local want=$1 label=$2; shift 2
  local got
  got=$(api "$@")
  if [ "$got" != "$want" ]; then
    echo "FAILED: $label: status $got, want $want; error: $(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print(d.get("error", ""), d.get("message", ""))' "$W/out.json" 2>/dev/null)"
    exit 1
  fi
  echo "ok: $label"
}
field() { python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$W/out.json" "$1"; }

step "build the A1 program (main) and the step-2 program"
(cd "$OLD_SRC" && git log --oneline -1 && go build -o "$W/panel-a1" ./panel/cmd/mimas-panel)
(cd "$NEW_SRC" && git log --oneline -1 && go build -o "$W/panel-a2" ./panel/cmd/mimas-panel)

step "an A1 installation: one role owns the schema and serves"
OLD_PW=$(secret)
psql_pg -c "CREATE ROLE $OLD_ROLE LOGIN PASSWORD '$OLD_PW'" -c "CREATE DATABASE $LIVE OWNER $OLD_ROLE"
url_file "$W/a1-database-url" "$OLD_ROLE" "$OLD_PW" "$LIVE"
cat > "$W/a1.json" <<EOF
{"listen":"127.0.0.1:$PORT","database_url_file":"$W/a1-database-url","authorization_lease_ttl":"1h","shutdown_timeout":"5s","control":{"listen":"127.0.0.1:18432","ca_key_file":"$W/ca.key","ca_cert_file":"$W/ca.crt","server_names":["127.0.0.1"]}}
EOF
"$W/panel-a1" migrate -config "$W/a1.json"
"$W/panel-a1" init-ca -config "$W/a1.json"
"$W/panel-a1" setup-token -config "$W/a1.json" -out "$W/setup-token" >/dev/null
"$W/panel-a1" serve -config "$W/a1.json" >"$W/a1.log" 2>&1 &
SERVE_PID=$!
wait_ready || { echo "A1 panel did not start"; exit 1; }
ADMIN_PW=$(secret)
expect 201 "POST /api/v1/setup" POST /api/v1/setup '' "{\"setup_token\":\"$(cat "$W/setup-token")\",\"username\":\"admin\",\"password\":\"$ADMIN_PW\"}"
expect 401 "POST /api/v1/sessions" POST /api/v1/sessions '' '{"username":"admin","password":"wrong wrong wrong wrong"}'
expect 401 "POST /api/v1/sessions" POST /api/v1/sessions '' '{"username":"nobody-here","password":"wrong wrong wrong wrong"}'
expect 201 "POST /api/v1/sessions" POST /api/v1/sessions '' "{\"username\":\"admin\",\"password\":\"$ADMIN_PW\"}"
SESSION=$(field token)
expect 201 "POST /api/v1/nodes" POST /api/v1/nodes "$SESSION" '{"name":"eu-1"}'
expect 201 "POST /api/v1/api-tokens" POST /api/v1/api-tokens "$SESSION" '{"name":"shop","scopes":["entitlements:read","entitlements:write"],"expires_in":"24h","integration":"shop"}'
TOKEN=$(field token)
expect 200 "PUT /api/v1/entitlements/sub-1" PUT /api/v1/entitlements/sub-1 "$TOKEN" '{"event_id":"e1","version":1,"user_handle":"alice","state":"active"}'
stop_serve
counts() { # url
  psql "$1" -Atc "SELECT (SELECT count(*) FROM mimas.admins)||' admins, '||(SELECT count(*) FROM mimas.nodes)||' nodes, '||
    (SELECT count(*) FROM mimas.entitlements)||' rights, '||(SELECT count(*) FROM mimas.api_tokens)||' API tokens, '||
    (SELECT count(*) FROM mimas.audit_events)||' audit records, last audit id '||(SELECT max(id) FROM mimas.audit_events)"
}
BEFORE=$(counts "$(cat "$W/a1-database-url")")
echo "A1 data: $BEFORE"

step "runbook step 2, exactly as documented: the backup into /root"
# docs/runbooks/database-roles.md, with the database name of this rehearsal
sudo -n sh -c "umask 077 && sudo -u postgres pg_dump --format=custom $LIVE > $DUMP"
echo "backup exit code: $?"
PERMS=$(sudo -n stat -c '%a %U:%G' "$DUMP")
SIZE=$(sudo -n stat -c '%s' "$DUMP")
TABLES=$(sudo -n sh -c "sudo -u postgres pg_restore --list < $DUMP" | grep -c 'TABLE DATA')
echo "backup file: $PERMS, $SIZE bytes, $TABLES tables with data"
test "$PERMS" = "600 root:root" && test "$SIZE" -gt 0 && test "$TABLES" -gt 0

step "the copy: the backup restored into a new database (the runbook's restore form)"
psql_pg -c "CREATE DATABASE $COPY OWNER $OLD_ROLE"
sudo -n sh -c "sudo -u postgres pg_restore --exit-on-error --single-transaction -d $COPY < $DUMP"
url_file "$W/copy-owner-url" "$OLD_ROLE" "$OLD_PW" "$COPY"
COPIED=$(counts "$(cat "$W/copy-owner-url")")
test "$COPIED" = "$BEFORE" && echo "copy matches the A1 data"

step "runbook on the copy: mimas_app (here a login role in the test group mimas_app), two files, migrate as the old role"
APP_PW=$(secret)
psql_pg -c "CREATE ROLE $APP_ROLE LOGIN PASSWORD '$APP_PW' IN ROLE mimas_app"
url_file "$W/copy-app-url" "$APP_ROLE" "$APP_PW" "$COPY"
cat > "$W/a2.json" <<EOF
{"listen":"127.0.0.1:$PORT","database_url_file":"$W/copy-app-url","migrate_database_url_file":"$W/copy-owner-url","kek_file":"$W/kek","authorization_lease_ttl":"1h","shutdown_timeout":"5s","control":{"listen":"127.0.0.1:18432","ca_key_file":"$W/ca.key","ca_cert_file":"$W/ca.crt","server_names":["127.0.0.1"]}}
EOF
"$W/panel-a2" init-keys -out "$W/kek"
"$W/panel-a2" migrate -config "$W/a2.json"
# The A1 throttle kept the typed unknown name; after migration 15 only its key is left.
THROTTLE=$(psql "$(cat "$W/copy-owner-url")" -Atc "SELECT count(*) || ' rows, name kept: ' || coalesce(bool_or(row_to_json(t)::text LIKE '%nobody-here%'), false) FROM mimas.login_throttle t")
echo "throttle after migration 15: $THROTTLE"
test "$THROTTLE" = "1 rows, name kept: false"

step "serve as mimas_app on the copy"
"$W/panel-a2" serve -config "$W/a2.json" >"$W/a2.log" 2>&1 &
SERVE_PID=$!
wait_ready || { echo "step-2 panel did not start:"; sed -E 's/postgres:\/\/[^ ]*/<url>/g' "$W/a2.log"; exit 1; }
expect 201 "POST /api/v1/sessions" POST /api/v1/sessions '' "{\"username\":\"admin\",\"password\":\"$ADMIN_PW\"}" && echo "the A1 administrator logs in"
SESSION=$(field token)
expect 200 "GET /api/v1/nodes" GET /api/v1/nodes "$SESSION" && python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print("nodes:", [n["name"] for n in d["nodes"]])' "$W/out.json"
expect 200 "GET /api/v1/entitlements/sub-1" GET "/api/v1/entitlements/sub-1" "$TOKEN" && echo "the A1 integration token still reads its right"
expect 200 "GET /api/v1/audit?limit=500" GET "/api/v1/audit?limit=500" "$SESSION" && python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print("audit records readable:", len(d["events"]))' "$W/out.json"
stop_serve
AFTER=$(counts "$(cat "$W/copy-owner-url")")
echo "after the move: $AFTER"

step "rights of mimas_app on the copy"
for q in "UPDATE mimas.audit_events SET outcome = 'x'" "DELETE FROM mimas.audit_events" "TRUNCATE mimas.audit_events" \
  "ALTER TABLE mimas.audit_events DISABLE TRIGGER audit_events_no_change" "CREATE TABLE mimas.extra (id int)" "SET ROLE $OLD_ROLE"; do
  if psql "$(cat "$W/copy-app-url")" -Atqc "$q" >/dev/null 2>"$W/err"; then echo "ALLOWED (wrong): $q"; exit 1; fi
  echo "refused: $q -> $(sed -E 's/^psql:[^E]*//' "$W/err" | head -1)"
done

step "serve as the old A1 role is refused"
cat > "$W/wrong.json" <<EOF
{"listen":"127.0.0.1:$PORT","database_url_file":"$W/copy-owner-url","authorization_lease_ttl":"1h","shutdown_timeout":"5s","control":{"listen":"127.0.0.1:18432","ca_key_file":"$W/ca.key","ca_cert_file":"$W/ca.crt","server_names":["127.0.0.1"]}}
EOF
if "$W/panel-a2" serve -config "$W/wrong.json" >"$W/wrong.log" 2>&1; then echo "serve ran as the owner (wrong)"; exit 1; fi
grep -o 'the database role is not allowed to serve[^(]*' "$W/wrong.log" | head -1

step "runbook step 8, rollback exactly as documented, on the copy"
sudo -n -u postgres dropdb "$COPY"
sudo -n -u postgres createdb -O "$OLD_ROLE" "$COPY"
sudo -n sh -c "sudo -u postgres pg_restore --exit-on-error --single-transaction -d $COPY < $DUMP"
echo "restore exit code: $?"
ROLLED=$(counts "$(cat "$W/copy-owner-url")")
VERSION=$(psql "$(cat "$W/copy-owner-url")" -Atc "SELECT max(version_id) FROM public.goose_db_version WHERE is_applied")
echo "after the rollback: schema version $VERSION; $ROLLED"
test "$VERSION" = 12 && test "$ROLLED" = "$BEFORE"
cat > "$W/rollback.json" <<EOF
{"listen":"127.0.0.1:$PORT","database_url_file":"$W/copy-owner-url","authorization_lease_ttl":"1h","shutdown_timeout":"5s","control":{"listen":"127.0.0.1:18432","ca_key_file":"$W/ca.key","ca_cert_file":"$W/ca.crt","server_names":["127.0.0.1"]}}
EOF
"$W/panel-a1" serve -config "$W/rollback.json" >"$W/rollback.log" 2>&1 &
SERVE_PID=$!
wait_ready || { echo "the A1 program did not start after the rollback"; exit 1; }
expect 201 "POST /api/v1/sessions" POST /api/v1/sessions '' "{\"username\":\"admin\",\"password\":\"$ADMIN_PW\"}" && echo "the A1 program serves the restored copy; the administrator logs in"
stop_serve
echo "REHEARSAL OK"
