#!/usr/bin/env bash
# A0-01, part 3: how to END the active sessions of a revoked user in Xray-core
# (MIM-SUB-003) and the p95 of revocation for new connections.
#
# For every mechanism a fresh Xray server is started with two users. Both
# start a long rate-limited download; the mechanism is applied to alice only.
# Measured: does alice's running download end (and how fast), are bob's
# running download and new connections affected, is alice refused afterwards.
#
# Runs on a TEST VPS as a regular user. Everything listens on 127.0.0.1: no
# ports are opened, the firewall, SSH and systemd are not touched.
#
#   XRAY_SHA256=<sha256 of Xray-linux-64.zip> bash spikes/a0-01-engine/sessions.sh
#
# Environment: XRAY_VERSION (v26.10.31), XRAY_SHA256, TARGET (www.microsoft.com:443),
#              WORKDIR ($HOME/mimas-a0-01-sessions), REPEAT (25, p95 runs),
#              RESTART_REPEAT (20), USER_COUNT (1000, restart configuration)
set -euo pipefail
umask 077
unset no_proxy NO_PROXY all_proxy ALL_PROXY
SOCKS_CURL=(curl --noproxy '' -s)
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

XRAY_VERSION=${XRAY_VERSION:-v26.10.31}
TARGET=${TARGET:-www.microsoft.com:443}
SNI=${TARGET%%:*}
WORKDIR=${WORKDIR:-$HOME/mimas-a0-01-sessions}
REPEAT=${REPEAT:-25}
RESTART_REPEAT=${RESTART_REPEAT:-20}
USER_COUNT=${USER_COUNT:-1000}
for setting in REPEAT RESTART_REPEAT USER_COUNT; do
  [[ ${!setting} =~ ^[1-9][0-9]{0,5}$ ]] || { echo "invalid $setting" >&2; exit 1; }
done
(( USER_COUNT >= 2 )) || { echo 'USER_COUNT must be at least 2' >&2; exit 1; }
API=127.0.0.1:10185 SERVER_PORT=24543 HTTP_PORT=18180 TAG=vless-reality
declare -A SOCKS=([alice]=10901 [bob]=10902)
BIN=$WORKDIR/bin CFG=$WORKDIR/cfg LOG=$WORKDIR/log DATA=$WORKDIR/www REPORT=$WORKDIR/results.md
mkdir -p "$BIN" "$CFG" "$LOG" "$DATA"
chmod 700 "$WORKDIR" "$CFG"

PIDS=()
cleanup() { for p in "${PIDS[@]:-}"; do [[ -n "$p" ]] && kill "$p" 2>/dev/null || true; done; wait 2>/dev/null || true; }
trap cleanup EXIT
now_ms() { date +%s%3N; }
say() { printf '\n== %s\n' "$*"; }
rec() { printf '%s\n' "$*" >>"$REPORT"; }
for t in curl unzip python3 sha256sum; do command -v "$t" >/dev/null || { echo "missing: $t"; exit 1; }; done
for p in "${API##*:}" "$SERVER_PORT" "$HTTP_PORT" "${SOCKS[alice]}" "${SOCKS[bob]}"; do
  (exec 3<>"/dev/tcp/127.0.0.1/$p") 2>/dev/null && { echo "port $p is in use (another test running?)"; exit 1; }
done
wait_port() { local t0; t0=$(now_ms); while (( $(now_ms) - t0 < $2 )); do
  (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null && return 0; sleep 0.02; done; return 1; }

# ---------------------------------------------------------------- Xray
ZIP=$WORKDIR/xray.zip URL=https://github.com/XTLS/Xray-core/releases/download/$XRAY_VERSION/Xray-linux-64.zip
[[ -f "$ZIP" ]] || curl -fsSL --proto '=https' --tlsv1.2 -o "$ZIP" "$URL"
GOT=$(sha256sum "$ZIP" | awk '{print $1}')
[[ -n "${XRAY_SHA256:-}" && "${XRAY_SHA256,,}" == "$GOT" ]] || { echo "set XRAY_SHA256 (got $GOT)"; exit 1; }
unzip -oq "$ZIP" -d "$BIN"
XRAY=$BIN/xray
export XRAY_LOCATION_ASSET=$BIN
KEYS=$("$XRAY" x25519)
PRIV=$(awk -F': *' 'tolower($1) ~ /private/ {print $2; exit}' <<<"$KEYS")
PUB=$(awk -F': *' 'tolower($1) ~ /public|password/ {print $2; exit}' <<<"$KEYS")
[[ -n "$PRIV" && -n "$PUB" ]] || { echo 'cannot parse Xray key fields' >&2; exit 1; }
SID=$(head -c 8 /dev/urandom | od -An -tx1 | tr -d ' \n')
declare -A UUID=([alice]=$("$XRAY" uuid) [bob]=$("$XRAY" uuid))

client() { printf '{"id":"%s","email":"%s","flow":"xtls-rprx-vision","level":0}' "${UUID[$1]}" "$1"; }
inbound() { # clients-json
  printf '{"tag":"%s","listen":"127.0.0.1","port":%s,"protocol":"vless","settings":{"clients":[%s],"decryption":"none"},' "$TAG" "$SERVER_PORT" "$1"
  printf '"streamSettings":{"network":"tcp","security":"reality","realitySettings":{"show":false,"target":"%s","serverNames":["%s"],"privateKey":"%s","shortIds":["%s"]}}}' "$TARGET" "$SNI" "$PRIV" "$SID"
}
server_cfg() { # clients-json [total users] -> candidate.json
  cat >"$CFG/candidate.json" <<EOF
{"log":{"loglevel":"warning","access":"none","error":"$LOG/server-error.log"},
 "api":{"tag":"api","listen":"$API","services":["HandlerService","StatsService","RoutingService"]},
 "stats":{},
 "policy":{"levels":{"0":{"statsUserUplink":true,"statsUserDownlink":true,"statsUserOnline":true}}},
 "inbounds":[$(inbound "$1")],
 "outbounds":[{"tag":"direct","protocol":"freedom","settings":{"finalRules":[
   {"action":"allow","ip":["127.0.0.1/32"],"port":"$HTTP_PORT","network":"tcp"}]}},
  {"tag":"blocked","protocol":"blackhole"}],
 "routing":{"rules":[]}}
EOF
  if [[ -n ${2:-} ]]; then
    python3 - "$CFG/candidate.json" "$2" <<'PY'
import json, sys, uuid
path, count = sys.argv[1], int(sys.argv[2])
with open(path) as stream:
    cfg = json.load(stream)
clients = cfg['inbounds'][0]['settings']['clients']
clients.extend(dict(id=str(uuid.uuid4()), email=f'load-{i}', flow='xtls-rprx-vision', level=0)
               for i in range(count-len(clients)))
with open(path, 'w') as stream:
    json.dump(cfg, stream)
PY
  fi
  # A bad replacement must not stop the currently working engine.
  "$XRAY" run -test -c "$CFG/candidate.json" >"$LOG/config-test.log" 2>&1
  mv "$CFG/candidate.json" "$CFG/server.json"
}
for u in alice bob; do
  cat >"$CFG/client-$u.json" <<EOF
{"log":{"loglevel":"warning","access":"none"},
 "inbounds":[{"listen":"127.0.0.1","port":${SOCKS[$u]},"protocol":"socks","settings":{"udp":false}}],
 "outbounds":[{"protocol":"vless","settings":{"vnext":[{"address":"127.0.0.1","port":$SERVER_PORT,
   "users":[{"id":"${UUID[$u]}","encryption":"none","flow":"xtls-rprx-vision"}]}]},
   "streamSettings":{"network":"tcp","security":"reality",
     "realitySettings":{"fingerprint":"chrome","serverName":"$SNI","publicKey":"$PUB","shortId":"$SID"}}}]}
EOF
done
printf '{"inbounds":[%s]}\n' "$(inbound "$(client bob)")" >"$CFG/inbound-bob-only.json"
printf '{"inbounds":[%s]}\n' "$(inbound "$(client bob)")" >"$CFG/add-bob.json"
cat >"$CFG/rule-block-alice.json" <<'EOF'
{"routing":{"rules":[{"ruleTag":"revoke-alice","user":["alice"],"outboundTag":"blocked"}]}}
EOF

python3 "$SCRIPT_DIR/session_tools.py" origin "$HTTP_PORT" >"$LOG/http.log" 2>&1 &
PIDS+=($!)
wait_port "$HTTP_PORT" 5000

SERVER_PID=""
start_server() { "$XRAY" run -c "$CFG/server.json" >>"$LOG/server-stdout.log" 2>&1 & SERVER_PID=$!; PIDS+=("$SERVER_PID"); wait_port "$SERVER_PORT" 15000; wait_port "${API##*:}" 5000; kill -0 "$SERVER_PID"; }
stop_server() { [[ -n "$SERVER_PID" ]] && { kill "$SERVER_PID" 2>/dev/null; wait "$SERVER_PID" 2>/dev/null || true; }; SERVER_PID=""; }
for u in alice bob; do "$XRAY" run -c "$CFG/client-$u.json" >"$LOG/client-$u.log" 2>&1 & PIDS+=($!); done
api() { local c=$1; shift; "$XRAY" api "$c" --server="$API" "$@"; }
probe() { "${SOCKS_CURL[@]}" -o /dev/null -w '%{http_code}' --max-time 3 --socks5-hostname "127.0.0.1:${SOCKS[$1]}" "http://127.0.0.1:$HTTP_PORT/small" || true; }
wait_state() { # user ok|fail timeout_ms -> ms or timeout
  local t0 c; t0=$(now_ms)
  while (( $(now_ms) - t0 < $3 )); do
    c=$(probe "$1")
    if [[ $2 == ok && $c == 200 ]] || [[ $2 == fail && $c != 200 ]]; then echo $(( $(now_ms) - t0 )); return; fi
    sleep 0.05
  done; echo timeout; }

# Origin throttles before Xray buffers; curl reads as fast as possible.
DL_PID=() DL_FILE=()
start_dl() { # user idx
  DL_FILE[$2]=$WORKDIR/dl-$1.bin; rm -f "${DL_FILE[$2]}"
  "${SOCKS_CURL[@]}" -o "${DL_FILE[$2]}" --max-time 60 --socks5-hostname "127.0.0.1:${SOCKS[$1]}" "http://127.0.0.1:$HTTP_PORT/stream" &
  DL_PID[$2]=$!
  PIDS+=("$!")
}
size() { stat -c %s "${DL_FILE[$1]}" 2>/dev/null || echo 0; }
assert_streams() {
  local before0 before1
  before0=$(size 0); before1=$(size 1)
  sleep 1
  (( $(size 0) > before0 && $(size 1) > before1 )) || { echo 'setup failed: downloads are not both growing' >&2; exit 1; }
}
stop_downloads() {
  kill "${DL_PID[0]}" "${DL_PID[1]}" 2>/dev/null || true
  wait "${DL_PID[0]}" "${DL_PID[1]}" 2>/dev/null || true
}

: >"$REPORT"
rec "# A0-01 part 3 — ending active sessions (MIM-SUB-003)"
rec ""
rec "- Date (UTC): $(date -u +%Y-%m-%dT%H:%M:%SZ)"
rec "- Host: $(. /etc/os-release && echo "$PRETTY_NAME"), kernel $(uname -r), $(nproc) vCPU"
rec "- $("$XRAY" version | head -1); REALITY target: $TARGET; SHA-256 \`$GOT\`"
rec "- Downloads: 64 MiB, source throttled to 16 KiB / 50 ms; curl is not throttled. Both streams must grow before the action. Observation: 10 s."
rec "- A stopped payload is not a per-user transport-close API. Restart kills the whole server process."
rec ""
rec "| # | Mechanism | alice's running download | bob's running download | alice new connection | bob new connection |"
rec "|---|---|---|---|---|---|"

run_case() { # id title action-function
  say "$1 $2"
  server_cfg "$(client alice),$(client bob)"
  start_server
  [[ $(wait_state alice ok 15000) != timeout && $(wait_state bob ok 15000) != timeout ]] || { echo 'setup failed: clients cannot connect' >&2; exit 1; }
  start_dl alice 0; start_dl bob 1
  assert_streams
  # No growth for 1.5 s is an observation of stopped payload, not the exact
  # transport-close time. stop_server waits for process exit; the restart
  # benchmark separately gives a conservative upper bound for that event.
  local t0 j s now deadline cut="still running after 10 s" bobdl="running"
  local -a last_sz=(0 0) last_t=(0 0)
  t0=$(now_ms)
  "$3"
  deadline=$(( $(now_ms) + 10000 ))
  last_sz=("$(size 0)" "$(size 1)"); last_t=("$t0" "$t0")
  while (( $(now_ms) < deadline )); do
    now=$(now_ms)
    for j in 0 1; do
      s=$(size $j)
      if (( s > last_sz[j] )); then last_sz[j]=$s; last_t[j]=$now; fi
    done
    if [[ $cut == still* ]] && (( now - last_t[0] > 1500 )); then cut="no payload growth for 1.5 s after action"; fi
    if [[ $bobdl == running ]] && (( now - last_t[1] > 1500 )); then bobdl="**no payload growth for 1.5 s after action**"; fi
    [[ $cut != still* && $bobdl != running ]] && break
    sleep 0.05
  done
  local an bn
  an=$(wait_state alice fail 5000); [[ $an == timeout ]] && an="**still allowed**" || an="refused ($an ms)"
  bn=$(wait_state bob ok 15000); [[ $bn == timeout ]] && bn="**broken**" || bn="ok ($bn ms)"
  rec "| $1 | $2 | $cut | $bobdl | $an | $bn |"
  [[ $an != '**still allowed**' ]] || { echo 'revoked user can still connect' >&2; exit 1; }
  if [[ $1 == M5 ]]; then
    [[ $cut != still* && $bobdl != running && $bn != '**broken**' ]] || { echo 'restart failed to stop payloads or recover bob' >&2; exit 1; }
  elif [[ $1 != M3 ]]; then
    [[ $bn != '**broken**' ]] || { echo 'healthy user was broken' >&2; exit 1; }
  fi
  stop_downloads
  api rmrules revoke-alice >/dev/null 2>&1 || true
  stop_server
}

m_rmu() { api rmu -tag="$TAG" alice >>"$LOG/api.log" 2>&1; }
m_rule() { m_rmu; api adrules -append "$CFG/rule-block-alice.json" >>"$LOG/api.log" 2>&1; }
m_sib() { m_rmu; api sib -outbound=blocked -inbound="$TAG" 127.0.0.1 >>"$LOG/api.log" 2>&1; }
m_reinbound() { api rmi "$TAG" >>"$LOG/api.log" 2>&1 && api adi "$CFG/inbound-bob-only.json" >>"$LOG/api.log" 2>&1; }
m_restart() { server_cfg "$(client bob)" "$USER_COUNT"; stop_server; start_server; }

run_case M1 "\`rmu\` only" m_rmu
run_case M2 "\`rmu\` + routing rule user→blackhole (\`adrules\`)" m_rule
run_case M3 "\`rmu\` + \`sib\` (block source IP; on loopback alice and bob share it, as behind NAT)" m_sib
run_case M4 "remove + re-add the inbound without alice (\`rmi\` + \`adi\`)" m_reinbound
run_case M5 "restart Xray with a re-materialized config without alice" m_restart

# ---------------------------------------------------------------- p95 of rmu for new connections
say "p95: $REPEAT x adu/rmu"
server_cfg "$(client alice)"
start_server
wait_state alice ok 15000 >/dev/null
times=()
for ((i = 1; i <= REPEAT; i++)); do
  api adu "$CFG/add-bob.json" >>"$LOG/api.log" 2>&1
  [[ $(wait_state bob ok 15000) != timeout ]] || { echo "rmu sample $i: bob setup failed" >&2; exit 1; }
  t0=$(now_ms)
  api rmu -tag="$TAG" bob >>"$LOG/api.log" 2>&1
  t=$(wait_state bob fail 15000)
  [[ $t != timeout && $(probe alice) == 200 ]] && kill -0 "$SERVER_PID" || { echo "rmu sample $i failed or healthy peer unavailable" >&2; exit 1; }
  times+=($(( $(now_ms) - t0 )))
done
stop_server
stats=$(printf '%s\n' "${times[@]}" | python3 "$SCRIPT_DIR/session_tools.py" stats "$REPEAT")
rec ""
rec "**Revocation of new connections (\`rmu\` → first refused probe), $REPEAT runs:** $stats"
rec "All samples include API + the refused bob probe + a successful alice health probe (milliseconds). Percentiles: nearest rank."

# Materialize and validate from current rights, kill the old process, then
# prove the removed credential stays denied and an unaffected user reconnects.
say "restart: $RESTART_REPEAT runs with $USER_COUNT users"
restarts=() ready=()
for ((i = 1; i <= RESTART_REPEAT; i++)); do
  server_cfg "$(client alice),$(client bob)" "$USER_COUNT"
  start_server
  [[ $(wait_state alice ok 15000) != timeout && $(wait_state bob ok 15000) != timeout ]] || { echo "restart sample $i: setup failed" >&2; exit 1; }
  start_dl alice 0; start_dl bob 1
  assert_streams
  t0=$(now_ms)
  m_restart
  ready+=("$(( $(now_ms) - t0 ))")
  [[ $(wait_state bob ok 15000) != timeout && $(wait_state alice fail 15000) != timeout ]] || { echo "restart sample $i: rights or recovery failed" >&2; exit 1; }
  restarts+=("$(( $(now_ms) - t0 ))")
  # No buffered payload may keep growing after the two probes finish.
  a0=$(size 0); b0=$(size 1); sleep 0.2
  [[ $(size 0) == "$a0" && $(size 1) == "$b0" ]] || { echo "restart sample $i: old payload still growing" >&2; exit 1; }
  stop_downloads
  stop_server
done
rec ""
rec "**Validated restart, $USER_COUNT users, $RESTART_REPEAT runs, API port ready (ms):** $(printf '%s\n' "${ready[@]}" | python3 "$SCRIPT_DIR/session_tools.py" stats "$RESTART_REPEAT")"
rec "**Validated restart → bob reconnected and alice refused (ms):** $(printf '%s\n' "${restarts[@]}" | python3 "$SCRIPT_DIR/session_tools.py" stats "$RESTART_REPEAT")"
rec ""
rec "Probe = HTTP request through the client (3 s timeout, every 50 ms); the time includes the API call. Loopback only: real network latency is not included."
rec "Restart samples include materialization, config validation, stop/start and health probes. This is not Panel-to-Node latency; no production Agent, persistent Access State, quotas or clock faults are exercised."
say "Done"
cat "$REPORT"
