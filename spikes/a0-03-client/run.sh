#!/usr/bin/env bash
# A0-03 Client — a real subscription for Happ on a TEST VPS.
#
#   sudo MIMAS_SUB_BIN=/path/to/mimas-sub bash spikes/a0-03-client/run.sh start --i-understand-this-is-a-test-vps
#   sudo bash spikes/a0-03-client/run.sh status     # services, traffic of the test user
#   sudo bash spikes/a0-03-client/run.sh summary    # which headers the client sent (no addresses)
#   sudo bash spikes/a0-03-client/run.sh stop       # stop and remove everything
#
# What it starts (transient systemd units, gone after "stop" or a reboot):
#   mimas-a0-03-xray  Xray-core VLESS TCP REALITY on 0.0.0.0:$XRAY_PORT (default 443),
#                     one throw-away user; stats API on 127.0.0.1 only
#   mimas-a0-03-sub   mimas-sub (spikes/a0-03-client) on 0.0.0.0:$SUB_PORT (default 8080)
# Both run as a DynamicUser with systemd hardening; secrets come in via
# LoadCredential. It does NOT change SSH, the firewall or other services.
# Connection proof = traffic counters of the test user. The access log is
# off ("access":"none"): without it Xray prints every destination to the
# journal, i.e. the sites the phone visits.
#
# Env: PUBLIC_HOST (default: the source address of the default route),
#      XRAY_PORT=443, SUB_PORT=8080, TARGET=www.microsoft.com:443,
#      XRAY_VERSION=v26.10.31, XRAY_SHA256 (default: the hash checked in A0-01).
set -euo pipefail

D=/opt/mimas-a0-03
XRAY_VERSION=${XRAY_VERSION:-v26.10.31}
XRAY_SHA256=${XRAY_SHA256:-e4bd9119f50ae7c41658b1abd0679ae06f98bd864a2907ff33f2f2cf7081b214}
XRAY_PORT=${XRAY_PORT:-443}
SUB_PORT=${SUB_PORT:-8080}
API=127.0.0.1:10095 # not 10085: that is the A0-01 API port
TARGET=${TARGET:-www.microsoft.com:443}
SNI=${TARGET%%:*}
EMAIL=a0-03
STATE=/var/lib/private/mimas-a0-03

say() { printf 'a0-03: %s\n' "$*"; }
die() { printf 'a0-03: ERROR: %s\n' "$*" >&2; exit 1; }
[[ $EUID -eq 0 ]] || die "run as root (sudo)"

harden=(--property=DynamicUser=yes --property=NoNewPrivileges=yes --property=ProtectSystem=strict
  --property=ProtectHome=yes --property=PrivateTmp=yes --property=PrivateDevices=yes
  --property=ProtectKernelTunables=yes --property=ProtectKernelModules=yes --property=ProtectControlGroups=yes
  --property=RestrictNamespaces=yes --property=LockPersonality=yes --property=RestrictSUIDSGID=yes
  --property=RestrictAddressFamilies="AF_INET AF_INET6 AF_UNIX AF_NETLINK")

port_free() { ! ss -Hltn | awk '{print $4}' | grep -qE "[:.]$1\$"; }

cmd_start() {
  [[ "${1:-}" == --i-understand-this-is-a-test-vps ]] || die "only on a TEST server: add --i-understand-this-is-a-test-vps"
  [[ -x "${MIMAS_SUB_BIN:-}" ]] || die "set MIMAS_SUB_BIN to a built mimas-sub (go build -o /tmp/mimas-sub ./spikes/a0-03-client)"
  [[ ! -e "$D" ]] || die "$D exists: run 'stop' first"
  for p in "$XRAY_PORT" "$SUB_PORT" "${API##*:}"; do port_free "$p" || die "port $p is already in use"; done
  for t in curl unzip openssl systemd-run; do command -v "$t" >/dev/null || die "missing $t (apt-get install -y $t)"; done
  local host=${PUBLIC_HOST:-$(ip -4 route get 1.1.1.1 | awk '{for (i = 1; i < NF; i++) if ($i == "src") print $(i + 1)}')}
  [[ -n "$host" ]] || die "cannot detect the public address; set PUBLIC_HOST"

  install -d -m 0755 "$D" "$D/bin"
  install -d -m 0700 "$D/secret"
  say "download Xray $XRAY_VERSION and check SHA-256"
  local zip="$D/xray.zip"
  curl -fsSL --proto '=https' --tlsv1.2 -o "$zip" "https://github.com/XTLS/Xray-core/releases/download/$XRAY_VERSION/Xray-linux-64.zip"
  echo "$XRAY_SHA256  $zip" | sha256sum -c --quiet - || { rm -rf "$D"; die "Xray zip SHA-256 mismatch"; }
  unzip -q -o "$zip" xray geoip.dat geosite.dat -d "$D/bin"
  rm -f "$zip"
  install -m 0755 "$MIMAS_SUB_BIN" "$D/bin/mimas-sub"
  chmod 0755 "$D/bin/xray"

  local keys priv pub sid uuid token revoked
  keys=$("$D/bin/xray" x25519)
  priv=$(awk -F': *' 'tolower($1) ~ /private/ {print $2; exit}' <<<"$keys")
  pub=$(awk -F': *' 'tolower($1) ~ /public|password/ {print $2; exit}' <<<"$keys")
  [[ -n "$priv" && -n "$pub" ]] || die "cannot parse 'xray x25519'"
  sid=$(openssl rand -hex 8)
  uuid=$("$D/bin/xray" uuid)
  token=$(openssl rand -hex 16)
  revoked=$(openssl rand -hex 16)
  (
    umask 077
    cat >"$D/secret/xray.json" <<EOF
{"log":{"loglevel":"warning","access":"none","dnsLog":false},
 "api":{"tag":"api","services":["StatsService"]},
 "stats":{},
 "policy":{"levels":{"0":{"statsUserUplink":true,"statsUserDownlink":true}}},
 "inbounds":[
  {"tag":"vless-reality","listen":"0.0.0.0","port":$XRAY_PORT,"protocol":"vless",
   "settings":{"clients":[{"id":"$uuid","email":"$EMAIL","flow":"xtls-rprx-vision","level":0}],"decryption":"none"},
   "streamSettings":{"network":"tcp","security":"reality",
     "realitySettings":{"show":false,"target":"$TARGET","serverNames":["$SNI"],"privateKey":"$priv","shortIds":["$sid"]}},
   "sniffing":{"enabled":true,"destOverride":["http","tls","quic"]}},
  {"tag":"api","listen":"${API%%:*}","port":${API##*:},"protocol":"dokodemo-door","settings":{"address":"127.0.0.1"}}],
 "outbounds":[{"tag":"direct","protocol":"freedom"}],
 "routing":{"rules":[{"inboundTag":["api"],"outboundTag":"api"}]}}
EOF
    printf 'vless://%s@%s:%s?type=tcp&security=reality&pbk=%s&fp=chrome&sni=%s&sid=%s&flow=xtls-rprx-vision#Mimas%%20A0-03\n' \
      "$uuid" "$host" "$XRAY_PORT" "$pub" "$SNI" "$sid" >"$D/secret/links"
    printf '%s\n' "$token" >"$D/secret/token"
    printf '%s\n' "$revoked" >"$D/secret/revoked"
    printf 'http://%s:%s/sub/%s\n' "$host" "$SUB_PORT" "$token" >"$D/secret/sub-url"
    printf 'http://%s:%s/sub/%s\n' "$host" "$SUB_PORT" "$revoked" >"$D/secret/revoked-url"
  )
  "$D/bin/xray" run -test -c "$D/secret/xray.json" >/dev/null || die "xray rejected the configuration"

  say "start mimas-a0-03-xray on :$XRAY_PORT and mimas-a0-03-sub on :$SUB_PORT"
  systemd-run --quiet --unit=mimas-a0-03-xray "${harden[@]}" \
    --property=AmbientCapabilities=CAP_NET_BIND_SERVICE --property=CapabilityBoundingSet=CAP_NET_BIND_SERVICE \
    --property=LoadCredential=config.json:"$D/secret/xray.json" --setenv=XRAY_LOCATION_ASSET="$D/bin" \
    /bin/sh -c "exec $D/bin/xray run -c \"\$CREDENTIALS_DIRECTORY/config.json\""
  local expire=$(( $(date +%s) + 30 * 86400 ))
  systemd-run --quiet --unit=mimas-a0-03-sub "${harden[@]}" --property=CapabilityBoundingSet= \
    --property=StateDirectory=mimas-a0-03 \
    --property=LoadCredential=links:"$D/secret/links" --property=LoadCredential=token:"$D/secret/token" \
    --property=LoadCredential=revoked:"$D/secret/revoked" \
    /bin/sh -c "exec $D/bin/mimas-sub -listen :$SUB_PORT -links \"\$CREDENTIALS_DIRECTORY/links\" \
      -token-file \"\$CREDENTIALS_DIRECTORY/token\" -revoked-token-file \"\$CREDENTIALS_DIRECTORY/revoked\" \
      -log \"\$STATE_DIRECTORY/requests.jsonl\" -total 10737418240 -expire $expire \
      -announce 'Mimas A0-03: test subscription' -support-url https://github.com/1MIshots/Mimas"
  sleep 2
  systemctl is-active --quiet mimas-a0-03-xray || die "xray did not start: journalctl -u mimas-a0-03-xray"
  systemctl is-active --quiet mimas-a0-03-sub || die "mimas-sub did not start: journalctl -u mimas-a0-03-sub"
  if command -v qrencode >/dev/null; then
    qrencode -o "$D/secret/sub-qr.png" -s 8 <"$D/secret/sub-url"
    qrencode -o "$D/secret/revoked-qr.png" -s 8 <"$D/secret/revoked-url"
  fi
  say "running. Subscription URL and QR (secret, do not publish): $D/secret/sub-url, $D/secret/sub-qr.png"
}

cmd_status() {
  systemctl is-active mimas-a0-03-xray mimas-a0-03-sub || true
  if [[ -x "$D/bin/xray" ]]; then
    "$D/bin/xray" api statsquery --server="$API" -pattern "user>>>$EMAIL" 2>/dev/null |
      awk -F'"' '/"name"/ {n=$4} /"value"/ {gsub(/[^0-9]/, "", $0); print n ": " $0 " bytes"}' || true
  fi
  [[ -f "$STATE/requests.jsonl" ]] && say "subscription requests logged: $(wc -l <"$STATE/requests.jsonl")"
  return 0
}

cmd_summary() {
  [[ -f "$STATE/requests.jsonl" ]] || die "no request log yet ($STATE/requests.jsonl)"
  "$D/bin/mimas-sub" -summarize "$STATE/requests.jsonl"
}

cmd_stop() {
  systemctl stop mimas-a0-03-xray mimas-a0-03-sub 2>/dev/null || true
  systemctl reset-failed mimas-a0-03-xray mimas-a0-03-sub 2>/dev/null || true
  rm -rf -- "$D" "$STATE" /var/lib/mimas-a0-03
  say "stopped and removed"
}

case "${1:-}" in
  start) shift; cmd_start "$@" ;;
  status) cmd_status ;;
  summary) cmd_summary ;;
  stop) cmd_stop ;;
  *) sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac
