#!/usr/bin/env bash
# A0-01 Engine spike: dynamic user management, revocation latency, active
# sessions, traffic counters and restart behaviour of Xray-core (§16.1 of the spec).
#
# Runs on a TEST VPS only. Everything listens on 127.0.0.1: no ports are
# opened, the firewall, SSH and systemd are not touched. Works as a regular user.
#
#   XRAY_SHA256=<sha256 of Xray-linux-64.zip from the release page> ./run.sh
#
# Environment:
#   XRAY_VERSION   default v26.10.31
#   XRAY_SHA256    expected SHA-256 of the release zip (strongly recommended)
#   ACCEPT_HASH=1  continue without XRAY_SHA256 (the hash is recorded in the report)
#   TARGET         REALITY target, default www.microsoft.com:443
#   WORKDIR        default $HOME/mimas-a0-01
#   COMPILER_RUNTIME  optional path to runtime.json from spikes/a0-05-compiler, checked with `xray run -test`
#   LOCAL_TARGET=1 use a local `openssl s_server` (TLS 1.3, self-signed) as REALITY target,
#                  for hosts without direct internet access
set -euo pipefail
# Probes go to 127.0.0.1 through SOCKS; a NO_PROXY entry for 127.0.0.1 would make
# curl bypass the proxy and silently test nothing.
unset no_proxy NO_PROXY all_proxy ALL_PROXY
SOCKS_CURL=(curl --noproxy '' -s)

XRAY_VERSION="${XRAY_VERSION:-v26.10.31}"
if [[ "${LOCAL_TARGET:-0}" == 1 ]]; then TARGET="reality.test:28443"; else TARGET="${TARGET:-www.microsoft.com:443}"; fi
SNI="${TARGET%%:*}"
WORKDIR="${WORKDIR:-$HOME/mimas-a0-01}"
API="127.0.0.1:10085"
SERVER_PORT=24443
HTTP_PORT=18080
TAG="vless-reality"

BIN="$WORKDIR/bin"
CFG="$WORKDIR/cfg"
LOG="$WORKDIR/log"
DATA="$WORKDIR/www"
REPORT="$WORKDIR/results.md"
mkdir -p "$BIN" "$CFG" "$LOG" "$DATA"
chmod 700 "$WORKDIR" "$CFG"

PIDS=()
cleanup() {
  for p in "${PIDS[@]:-}"; do [[ -n "$p" ]] && kill "$p" 2>/dev/null || true; done
}
trap cleanup EXIT

now_ms() { date +%s%3N; }
wait_port() { # port timeout_ms -> ms until the TCP port accepts connections
  local t0; t0=$(now_ms)
  while (( $(now_ms) - t0 < $2 )); do
    (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null && { echo $(( $(now_ms) - t0 )); return; }
    sleep 0.02
  done
  echo timeout
}
say() { printf '\n== %s\n' "$*"; }
rec() { printf '%s\n' "$*" >>"$REPORT"; }
need() { command -v "$1" >/dev/null || { echo "missing: $1 (sudo apt-get install -y $2)"; exit 1; }; }

need curl curl
need unzip unzip
need python3 python3
need sha256sum coreutils

: >"$REPORT"
rec "# A0-01 results"
rec ""
rec "- Date (UTC): $(date -u +%Y-%m-%dT%H:%M:%SZ)"
rec "- Host: $(. /etc/os-release && echo "$PRETTY_NAME"), kernel $(uname -r), $(nproc) vCPU, $(free -m | awk '/Mem:/{print $2}') MiB RAM"
rec "- Xray requested: $XRAY_VERSION, REALITY target: $TARGET"
rec "- Test-only exception: freedom finalRules allow 127.0.0.1:$HTTP_PORT (Xray blocks private/loopback targets from VLESS inbounds by default)"

# ---------------------------------------------------------------- install
say "Download Xray $XRAY_VERSION"
ZIP="$WORKDIR/Xray-linux-64-$XRAY_VERSION.zip"
URL="https://github.com/XTLS/Xray-core/releases/download/$XRAY_VERSION/Xray-linux-64.zip"
[[ -f "$ZIP" ]] || curl -fL --proto '=https' --tlsv1.2 -o "$ZIP" "$URL"
curl -fsL --proto '=https' --tlsv1.2 -o "$ZIP.dgst" "$URL.dgst" || true
GOT=$(sha256sum "$ZIP" | awk '{print $1}')
DGST=$(awk -F'= *' 'tolower($1) ~ /sha2?-?256/ {print $2; exit}' "$ZIP.dgst" 2>/dev/null || true)
rec "- Zip SHA-256: \`$GOT\`; .dgst file says: \`${DGST:-n/a}\`; operator-supplied: \`${XRAY_SHA256:-none}\`"
if [[ -n "$DGST" && "$DGST" != "$GOT" ]]; then
  echo "SHA-256 does not match the .dgst published with the release. Aborting."; exit 1
fi
if [[ -n "${XRAY_SHA256:-}" ]]; then
  [[ "${XRAY_SHA256,,}" == "$GOT" ]] || { echo "SHA-256 mismatch with XRAY_SHA256. Aborting."; exit 1; }
elif [[ "${ACCEPT_HASH:-0}" != 1 ]]; then
  echo "Computed SHA-256: $GOT"
  echo "Compare it with the release page, then rerun with XRAY_SHA256=$GOT (or ACCEPT_HASH=1)."
  exit 1
fi
unzip -oq "$ZIP" -d "$BIN"
XRAY="$BIN/xray"
chmod +x "$XRAY"
export XRAY_LOCATION_ASSET="$BIN"
rec "- \`xray version\`: $("$XRAY" version | head -1)"
"$XRAY" help api >"$LOG/api-help.txt" 2>&1 || true

# ---------------------------------------------------------------- keys
say "Generate keys"
KEYS=$("$XRAY" x25519)
PRIV=$(printf '%s\n' "$KEYS" | awk -F': *' 'tolower($1) ~ /private/ {print $2; exit}')
PUB=$(printf '%s\n' "$KEYS" | awk -F': *' 'tolower($1) ~ /public|password/ {print $2; exit}')
[[ -n "$PRIV" && -n "$PUB" ]] || { echo "cannot parse 'xray x25519' output:"; printf '%s\n' "$KEYS" | sed 's/:.*/: <hidden>/'; exit 1; }
SID=$(head -c 8 /dev/urandom | od -An -tx1 | tr -d ' \n')
declare -A UUID
for u in u_alice u_bob; do UUID[$u]=$("$XRAY" uuid); done
rec "- x25519 output field names: $(printf '%s\n' "$KEYS" | awk -F':' '{printf "%s; ", $1}')"

client_json() { # user
  printf '{"id":"%s","email":"%s","flow":"xtls-rprx-vision","level":0}' "${UUID[$1]}" "$1"
}
inbound_json() { # clients-json
  cat <<EOF
{"tag":"$TAG","listen":"127.0.0.1","port":$SERVER_PORT,"protocol":"vless",
 "settings":{"clients":[$1],"decryption":"none"},
 "streamSettings":{"network":"tcp","security":"reality",
   "realitySettings":{"show":false,"target":"$TARGET","serverNames":["$SNI"],"privateKey":"$PRIV","shortIds":["$SID"]}},
 "sniffing":{"enabled":true,"destOverride":["http","tls","quic"]}}
EOF
}

cat >"$CFG/server.json" <<EOF
{"log":{"loglevel":"warning","access":"$LOG/server-access.log","error":"$LOG/server-error.log"},
 "api":{"tag":"api","listen":"$API","services":["HandlerService","StatsService"]},
 "stats":{},
 "policy":{"levels":{"0":{"statsUserUplink":true,"statsUserDownlink":true}},
           "system":{"statsInboundUplink":true,"statsInboundDownlink":true}},
 "inbounds":[$(inbound_json "$(client_json u_alice)")],
 "outbounds":[{"tag":"direct","protocol":"freedom","settings":{"finalRules":[
   {"action":"allow","ip":["127.0.0.1/32"],"port":"$HTTP_PORT","network":"tcp"}]}}],
 "routing":{"domainStrategy":"AsIs","rules":[]}}
EOF

client_cfg() { # user socks-port
  cat >"$CFG/client-$1.json" <<EOF
{"log":{"loglevel":"warning","error":"$LOG/client-$1.log"},
 "inbounds":[{"listen":"127.0.0.1","port":$2,"protocol":"socks","settings":{"udp":false}}],
 "outbounds":[{"protocol":"vless","settings":{"vnext":[{"address":"127.0.0.1","port":$SERVER_PORT,
   "users":[{"id":"${UUID[$1]}","encryption":"none","flow":"xtls-rprx-vision"}]}]},
   "streamSettings":{"network":"tcp","security":"reality",
     "realitySettings":{"fingerprint":"chrome","serverName":"$SNI","publicKey":"$PUB","shortId":"$SID"}}}]}
EOF
}
client_cfg u_alice 10801
client_cfg u_bob 10802
declare -A SOCKS=([u_alice]=10801 [u_bob]=10802)

# ---------------------------------------------------------------- config test
say "xray run -test"
for f in server client-u_alice client-u_bob; do
  if "$XRAY" run -test -c "$CFG/$f.json" >"$LOG/test-$f.txt" 2>&1; then r=ok; else r="FAILED (see log/test-$f.txt)"; fi
  rec "- \`run -test\` $f.json: $r"
done
if [[ -n "${COMPILER_RUNTIME:-}" ]]; then
  if "$XRAY" run -test -c "$COMPILER_RUNTIME" >"$LOG/test-compiler.txt" 2>&1; then r=ok; else r="FAILED (see log/test-compiler.txt)"; fi
  rec "- \`run -test\` A0-05 compiler runtime.json: $r"
fi

# ---------------------------------------------------------------- start
say "Start local HTTP target, server and clients"
if [[ "${LOCAL_TARGET:-0}" == 1 ]]; then
  need openssl openssl
  grep -q 'reality.test' /etc/hosts 2>/dev/null || { echo "LOCAL_TARGET=1 needs '127.0.0.1 reality.test' in /etc/hosts"; exit 1; }
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 2 \
    -subj "/CN=reality.test" -addext "subjectAltName=DNS:reality.test" \
    -keyout "$CFG/target.key" -out "$CFG/target.crt" >/dev/null 2>&1
  openssl s_server -quiet -accept 127.0.0.1:28443 -tls1_3 -alpn h2,http/1.1 -www \
    -cert "$CFG/target.crt" -key "$CFG/target.key" >"$LOG/target.log" 2>&1 &
  PIDS+=($!)
  rec "- REALITY target: local openssl s_server (TLS 1.3, self-signed) — not representative for censorship resistance"
fi
head -c 1048576 /dev/urandom >"$DATA/small"
head -c 20971520 /dev/urandom >"$DATA/20m"
head -c 314572800 /dev/zero >"$DATA/300m"
python3 -m http.server "$HTTP_PORT" --bind 127.0.0.1 --directory "$DATA" >"$LOG/http.log" 2>&1 &
PIDS+=($!)

start_server() {
  "$XRAY" run -c "$CFG/server.json" >"$LOG/server-stdout.log" 2>&1 &
  SERVER_PID=$!
  PIDS+=("$SERVER_PID")
}
start_server
READY=$(wait_port "$SERVER_PORT" 15000)
for u in u_alice u_bob; do
  "$XRAY" run -c "$CFG/client-$u.json" >"$LOG/client-$u-stdout.log" 2>&1 &
  PIDS+=($!)
done
for p in 10801 10802; do wait_port "$p" 5000 >/dev/null; done

probe() { # user -> prints HTTP code (000 on failure)
  "${SOCKS_CURL[@]}" -o /dev/null -w '%{http_code}' --max-time 3 \
    --socks5-hostname "127.0.0.1:${SOCKS[$1]}" "http://127.0.0.1:$HTTP_PORT/small" || true
}
wait_state() { # user want(ok|fail) timeout_ms -> prints elapsed ms or "timeout"
  local u=$1 want=$2 limit=$3 t0 code
  t0=$(now_ms)
  while (( $(now_ms) - t0 < limit )); do
    code=$(probe "$u")
    if [[ $want == ok && $code == 200 ]] || [[ $want == fail && $code != 200 ]]; then
      echo $(( $(now_ms) - t0 )); return
    fi
    sleep 0.1
  done
  echo timeout
}
api() { local c=$1; shift; "$XRAY" api "$c" --server="$API" "$@"; }  # flags before positional args
stat_val() { # name
  api statsquery -pattern "$1" 2>/dev/null | python3 -c '
import json,sys
try: d=json.load(sys.stdin)
except Exception: print("n/a"); sys.exit()
print(sum(int(s.get("value",0)) for s in d.get("stat",[]) if s.get("name")==sys.argv[1]))' "$1"
}

rec ""
rec "## Results"
rec ""
rec "| Test | Result |"
rec "|---|---|"

# T1 baseline
t=$(wait_state u_alice ok 10000)
rec "| T1 server start → port ready / then alice connects | ${READY} ms / ${t} ms |"
if [[ $(probe u_bob) == 200 ]]; then
  rec "| T1b bob (not in config) is refused | NO — probe is not going through the server, results below are invalid |"
  echo "Sanity check failed: an unknown user got through. Check proxy settings."; exit 1
fi
rec "| T1b bob (not in config) is refused | yes |"

# T2 add user without restart
inbound_json "$(client_json u_bob)" | sed '1s/^/{"inbounds":[/;$s/$/]}/' >"$CFG/add-bob.json"
t0=$(now_ms)
if api adu "$CFG/add-bob.json" >"$LOG/adu-bob.txt" 2>&1; then
  t=$(wait_state u_bob ok 10000)
  rec "| T2 add bob via \`api adu\` → first success | $(( $(now_ms) - t0 )) ms total, ${t} ms after command; server PID unchanged: $(kill -0 "$SERVER_PID" 2>/dev/null && echo yes || echo NO) |"
else
  rec "| T2 \`api adu\` | FAILED: $(head -c 300 "$LOG/adu-bob.txt" | tr '\n|' '  ') |"
fi

# T5 counters (before revocation, so bob has traffic)
before=$(stat_val "user>>>u_bob>>>traffic>>>downlink")
"${SOCKS_CURL[@]}" -o /dev/null --max-time 60 --socks5-hostname 127.0.0.1:10802 "http://127.0.0.1:$HTTP_PORT/20m" || true
sleep 1
after=$(stat_val "user>>>u_bob>>>traffic>>>downlink")
if [[ $before =~ ^[0-9]+$ && $after =~ ^[0-9]+$ ]]; then
  delta=$(( after - before ))
  rec "| T5 downlink counter for 20 971 520 B payload | $delta B (ratio $(python3 -c "print(round($delta/20971520,4))")) |"
else
  rec "| T5 statsquery | FAILED (before=$before after=$after) |"
fi

# T3 revoke: new connections
t0=$(now_ms)
if api rmu -tag="$TAG" u_bob >"$LOG/rmu-bob.txt" 2>&1; then
  t=$(wait_state u_bob fail 30000)
  rec "| T3 remove bob via \`api rmu\` → first refused new connection | ${t} ms after command ($(( $(now_ms) - t0 )) ms total) |"
else
  rec "| T3 \`api rmu\` | FAILED: $(head -c 300 "$LOG/rmu-bob.txt" | tr '\n|' '  ') |"
fi

# T9 re-add same email
if api adu "$CFG/add-bob.json" >"$LOG/adu-bob2.txt" 2>&1; then
  rec "| T9 re-add bob after removal | $(wait_state u_bob ok 10000) ms |"
else
  rec "| T9 re-add bob | FAILED: $(head -c 300 "$LOG/adu-bob2.txt" | tr '\n|' '  ') |"
fi

# T4 revoke during an active session
"${SOCKS_CURL[@]}" -o "$WORKDIR/dl.bin" --limit-rate 2M --max-time 120 \
  --socks5-hostname 127.0.0.1:10801 "http://127.0.0.1:$HTTP_PORT/300m" &
DL=$!
PIDS+=("$DL")
sleep 3
s0=$(stat -c %s "$WORKDIR/dl.bin" 2>/dev/null || echo 0)
api rmu -tag="$TAG" u_alice >"$LOG/rmu-alice.txt" 2>&1 || true
newconn=$(wait_state u_alice fail 30000)
line="new connections refused after ${newconn} ms; active download bytes:"
prev=$s0
for w in 5 15 30; do
  sleep $(( w - ${last:-0} )); last=$w
  s=$(stat -c %s "$WORKDIR/dl.bin" 2>/dev/null || echo 0)
  line="$line +${w}s $((s - prev > 0 ? 1 : 0))"
  prev=$s
done
kill "$DL" 2>/dev/null || true
rec "| T4 remove alice during active download | $line (1 = still transferring) |"

# T8 bulk add 100 users
clients=""
for i in $(seq 1 100); do
  id=$("$XRAY" uuid)
  clients+="${clients:+,}$(printf '{"id":"%s","email":"bulk_%03d","flow":"xtls-rprx-vision","level":0}' "$id" "$i")"
done
inbound_json "$clients" | sed '1s/^/{"inbounds":[/;$s/$/]}/' >"$CFG/add-bulk.json"
t0=$(now_ms)
if api adu "$CFG/add-bulk.json" >"$LOG/adu-bulk.txt" 2>&1; then r="$(( $(now_ms) - t0 )) ms"; else r="FAILED"; fi
rec "| T8 add 100 users in one \`api adu\` | $r; RSS of server: $(ps -o rss= -p "$SERVER_PID" | awk '{print int($1/1024)}') MiB |"

# T6/T7 restart: time to serve, counters, dynamic users
kill "$SERVER_PID"; wait "$SERVER_PID" 2>/dev/null || true
start_server
READY=$(wait_port "$SERVER_PORT" 15000)
t=$(wait_state u_alice ok 15000)
rec "| T7 restart → port ready / alice (removed via API in T4, still in the config file) connects again | ${READY} ms / ${t} ms — if a number: API removal is not persistent, the agent must regenerate the config before any restart |"
rec "| T6a bob (added via API) after restart | $( [[ $(probe u_bob) == 200 ]] && echo 'still works' || echo 'gone — must be re-applied by the agent' ) |"
rec "| T6b bob downlink counter after restart | $(stat_val "user>>>u_bob>>>traffic>>>downlink") |"

rec ""
rec "Logs: \`$LOG\`. Config files in \`$CFG\` contain private keys — do not share them."
say "Done. Results:"
cat "$REPORT"
