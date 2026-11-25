#!/usr/bin/env bash
# Mimas Node installer — A0-04 prototype (§6, MIM-NODE-005, MIM-SEC-003).
#
#   mimas-node-install.sh install  --manifest URL --trusted-key KEY [--token TOKEN] [--allow-downgrade]
#   mimas-node-install.sh rollback
#   mimas-node-install.sh uninstall [--yes] [--purge]
#   mimas-node-install.sh net apply [--ssh-port N] [--allow tcp:P|udp:P]... [--no-password-login] [--rollback-after SEC]
#   mimas-node-install.sh net remove [--rollback-after SEC] | net confirm [--from-console] | net rollback | net status
#
# Trust: KEY is the base64 Ed25519 public key (SPKI DER) of the release signer,
# shown in the panel's admin UI next to the install command. The manifest
# signature is checked with this key BEFORE anything else is read from the
# manifest; artifacts are checked against SHA-256 values from the verified
# manifest. A checksum downloaded next to a file is never trusted on its own.
#
# URLs: https:// or file:// (offline bundle copied to the server). Plain http
# is refused. Integrity always comes from the signature, never the transport.
#
# Network (net): SSH port / password login and a minimal nftables firewall are
# changed as one transaction. A rollback timer is armed BEFORE the first live
# change; the change is kept only after "net confirm" from a NEW SSH session on
# the new port, otherwise the timer restores the previous state. See the
# "network transaction" section below.
#
# MIMAS_ROOT (tests only) installs into a temporary root and skips systemd and
# user creation.
set -euo pipefail
umask 022

ROOT="${MIMAS_ROOT:-}"
OS_RELEASE="${MIMAS_OS_RELEASE:-/etc/os-release}"
OPT="$ROOT/opt/mimas-node"
STATE_DIR="$ROOT/var/lib/mimas-node"
STATE="$STATE_DIR/installed"
ETC="$ROOT/etc/mimas-node"
UNIT="$ROOT/etc/systemd/system/mimas-node.service"
KEEP_RELEASES=3

E_USAGE=2 E_PREFLIGHT=3 E_SIGNATURE=10 E_ARTIFACT=11 E_DOWNGRADE=12 E_NET=20

say() { printf 'mimas-install: %s\n' "$*"; }
die() { local code=$1; shift; printf 'mimas-install: ERROR: %s\n' "$*" >&2; exit "$code"; }
test_mode() { [[ -n "$ROOT" ]]; }

usage() {
  sed -n '3,9p' "$0" | sed 's/^# \{0,1\}//'
  exit "$E_USAGE"
}

# ---------------------------------------------------------------- preflight
preflight() {
  [[ "${BASH_VERSINFO[0]}" -ge 4 ]] || die "$E_PREFLIGHT" "bash 4+ required"
  if ! test_mode && [[ "$EUID" -ne 0 ]]; then die "$E_PREFLIGHT" "run as root (sudo)"; fi
  for t in curl sha256sum openssl sort; do
    command -v "$t" >/dev/null || die "$E_PREFLIGHT" "missing tool: $t (apt-get install -y $t)"
  done
  local id="" ver=""
  if [[ -r "$OS_RELEASE" ]]; then
    id=$(. "$OS_RELEASE" && echo "${ID:-}")
    ver=$(. "$OS_RELEASE" && echo "${VERSION_ID:-}")
  fi
  case "$id:$ver" in
    ubuntu:22.04 | ubuntu:24.04) ;;
    *) die "$E_PREFLIGHT" "OS '$id $ver' is not supported (Ubuntu 22.04 / 24.04 only, ADR-0001)" ;;
  esac
  case "$(uname -m)" in
    x86_64) ARCH=linux-amd64 ;;
    aarch64) ARCH=linux-arm64 ;;
    *) die "$E_PREFLIGHT" "architecture $(uname -m) is not supported" ;;
  esac
  mkdir -p "$STATE_DIR"
  local avail
  avail=$(df -Pk "$STATE_DIR" | awk 'NR==2 {print $4}')
  [[ "$avail" -ge 102400 ]] || die "$E_PREFLIGHT" "less than 100 MiB free on $(df -P "$STATE_DIR" | awk 'NR==2 {print $6}')"
}

lock() {
  mkdir -p "$STATE_DIR"
  if command -v flock >/dev/null; then
    exec 9>"$STATE_DIR/.lock"
    flock -n 9 || die "$E_PREFLIGHT" "another installer run is in progress"
  fi
}

# ---------------------------------------------------------------- download
check_url() {
  case "$1" in
    https://*) ;;
    file://*) ;;
    *) die "$E_USAGE" "manifest URL must use https: $1" ;;
  esac
}

fetch() { # url dest
  curl -fsSL --proto "=https,file" --proto-redir "=https" --tlsv1.2 --retry 3 --max-time 300 -o "$2" "$1"
}

# ---------------------------------------------------------------- trust
verify_signature() { # manifest sig key
  local key=$3 pem
  [[ "$key" =~ ^[A-Za-z0-9+/]{59}=?$|^[A-Za-z0-9+/]{60}$ ]] || die "$E_SIGNATURE" "trusted key has an unexpected format"
  pem="$STAGE/trusted.pem"
  printf -- '-----BEGIN PUBLIC KEY-----\n%s\n-----END PUBLIC KEY-----\n' "$key" >"$pem"
  openssl pkey -pubin -in "$pem" -noout -text 2>/dev/null | grep -q 'ED25519' ||
    die "$E_SIGNATURE" "trusted key is not an Ed25519 public key"
  [[ -s "$2" ]] || die "$E_SIGNATURE" "signature file is missing or empty"
  openssl pkeyutl -verify -pubin -inkey "$pem" -rawin -in "$1" -sigfile "$2" >/dev/null 2>&1 ||
    die "$E_SIGNATURE" "manifest signature is INVALID for the trusted key — refusing to install"
}

parse_manifest() { # file → M_VERSION M_SHA M_FILE
  local line n=0
  M_VERSION="" M_SHA="" M_FILE=""
  while IFS= read -r line; do
    n=$((n + 1))
    if [[ $n -eq 1 && "$line" != "mimas-manifest v1" ]]; then die "$E_SIGNATURE" "unknown manifest format"; fi
    read -r k a b c d <<<"$line" || true
    case "$k" in
      product) [[ "$a" == mimas-node ]] || die "$E_SIGNATURE" "manifest is for product '$a'" ;;
      version) M_VERSION=$a ;;
      artifact)
        if [[ "$a" == "$ARCH" ]]; then M_SHA=$b M_FILE=$c; fi
        [[ -z "${d:-}" ]] || die "$E_SIGNATURE" "malformed artifact line"
        ;;
    esac
  done <"$1"
  [[ "$M_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.]+)?$ ]] || die "$E_SIGNATURE" "invalid version '$M_VERSION'"
  [[ "$M_SHA" =~ ^[0-9a-f]{64}$ ]] || die "$E_SIGNATURE" "no artifact for $ARCH in manifest"
  [[ "$M_FILE" =~ ^[A-Za-z0-9._-]+$ && "$M_FILE" != *..* ]] || die "$E_SIGNATURE" "unsafe artifact name '$M_FILE'"
}

# ---------------------------------------------------------------- state
state_get() { [[ -f "$STATE" ]] && awk -F= -v k="$1" '$1==k {print $2}' "$STATE" || true; }
state_set() { # current previous
  local tmp="$STATE.tmp"
  printf 'current=%s\nprevious=%s\nupdated=%s\n' "$1" "$2" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >"$tmp"
  mv -f "$tmp" "$STATE"
}

switch_to() { # version
  ln -sfn "releases/$1" "$OPT/current.new"
  mv -Tf "$OPT/current.new" "$OPT/current"
}

prune() { # keep current, previous and the newest KEEP_RELEASES
  local cur prev keep v
  cur=$(state_get current) prev=$(state_get previous)
  keep=$(ls -1 "$OPT/releases" | sort -V | tail -n "$KEEP_RELEASES")
  for v in $(ls -1 "$OPT/releases"); do
    [[ "$v" == "$cur" || "$v" == "$prev" ]] && continue
    grep -qx -- "$v" <<<"$keep" && continue
    rm -rf -- "${OPT:?}/releases/$v"
  done
}

write_unit() {
  mkdir -p "$(dirname "$UNIT")"
  cat >"$UNIT.tmp" <<'EOF'
[Unit]
Description=Mimas Node Agent
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=300
StartLimitBurst=5

[Service]
User=mimas-node
Group=mimas-node
ExecStart=/opt/mimas-node/current/mimas-node
Restart=on-failure
RestartSec=5s
# Only the agent's own directories: /var/lib/mimas-node itself (installer
# state, the root-run net/ script copy) and /etc/mimas-node stay root's.
StateDirectory=mimas-node/agent
ReadWritePaths=-/etc/mimas-node/identity
UMask=0077
# Privileges: only binding ports <1024 (engines started by the agent on 443).
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
AmbientCapabilities=CAP_NET_BIND_SERVICE
NoNewPrivileges=true
RestrictSUIDSGID=true
# Filesystem, devices, kernel
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
PrivateDevices=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectKernelLogs=true
ProtectControlGroups=true
ProtectClock=true
ProtectHostname=true
ProtectProc=invisible
ProcSubset=pid
RemoveIPC=true
KeyringMode=private
# Process and system calls (Go binaries need no W+X memory)
RestrictNamespaces=true
RestrictRealtime=true
LockPersonality=true
MemoryDenyWriteExecute=true
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK
SystemCallArchitectures=native
SystemCallFilter=@system-service
SystemCallFilter=~@privileged
SystemCallErrorNumber=EPERM

[Install]
WantedBy=multi-user.target
EOF
  mv -f "$UNIT.tmp" "$UNIT"
}

# ---------------------------------------------------------------- commands
cmd_install() {
  local manifest="" key="" token="" allow_downgrade=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --manifest) manifest=${2:-}; shift 2 ;;
      --trusted-key) key=${2:-}; shift 2 ;;
      --token) token=${2:-}; shift 2 ;;
      --allow-downgrade) allow_downgrade=1; shift ;;
      *) usage ;;
    esac
  done
  [[ -n "$manifest" && -n "$key" ]] || usage
  check_url "$manifest"
  preflight
  lock

  STAGE=$(mktemp -d "$STATE_DIR/stage.XXXXXX")
  trap 'rm -rf -- "$STAGE"' EXIT
  fetch "$manifest" "$STAGE/manifest" || die "$E_SIGNATURE" "cannot download manifest"
  fetch "$manifest.sig" "$STAGE/manifest.sig" || die "$E_SIGNATURE" "cannot download manifest signature"
  verify_signature "$STAGE/manifest" "$STAGE/manifest.sig" "$key" # nothing is parsed before this
  parse_manifest "$STAGE/manifest"
  say "manifest signature OK: mimas-node $M_VERSION ($ARCH)"

  local cur prev
  cur=$(state_get current)
  if [[ -n "$cur" && "$cur" != "$M_VERSION" && $allow_downgrade -eq 0 ]]; then
    if [[ "$(printf '%s\n%s\n' "$cur" "$M_VERSION" | sort -V | tail -n1)" == "$cur" ]]; then
      die "$E_DOWNGRADE" "refusing downgrade $cur → $M_VERSION (old signed manifest?); use --allow-downgrade deliberately"
    fi
  fi

  local rel="$OPT/releases/$M_VERSION" changed=0
  if [[ "$cur" == "$M_VERSION" && -f "$rel/mimas-node" ]] &&
    [[ "$(sha256sum "$rel/mimas-node" | awk '{print $1}')" == "$M_SHA" ]]; then
    say "mimas-node $M_VERSION already installed and intact — nothing to do"
  else
    fetch "${manifest%/*}/$M_FILE" "$STAGE/artifact" || die "$E_ARTIFACT" "cannot download $M_FILE"
    local got
    got=$(sha256sum "$STAGE/artifact" | awk '{print $1}')
    [[ "$got" == "$M_SHA" ]] || die "$E_ARTIFACT" "SHA-256 mismatch for $M_FILE (got $got) — refusing to install"

    mkdir -p "$OPT/releases"
    local tmp="$OPT/releases/.tmp-$M_VERSION-$$"
    rm -rf -- "$tmp"
    mkdir -p "$tmp"
    install -m 0755 "$STAGE/artifact" "$tmp/mimas-node"
    install -m 0644 "$STAGE/manifest" "$tmp/manifest"
    rm -rf -- "$rel"
    mv -T "$tmp" "$rel"
    write_unit
    switch_to "$M_VERSION"
    if [[ "$cur" == "$M_VERSION" ]]; then prev=$(state_get previous); else prev=$cur; fi
    state_set "$M_VERSION" "$prev"
    prune
    changed=1
    say "installed mimas-node $M_VERSION${cur:+ (previous: $cur)}"
  fi

  # /etc/mimas-node is root's (0755, also holds the net firewall); the agent
  # owns only identity/ and the one-time enroll.token.
  mkdir -p "$ETC/identity"
  chmod 0755 "$ETC"
  chmod 0700 "$ETC/identity"
  if [[ -n "$token" ]]; then
    if [[ -n "$(ls -A "$ETC/identity" 2>/dev/null)" ]]; then
      say "node is already enrolled — enrollment token ignored (re-enroll from the panel to replace the identity)"
    else
      (umask 077 && printf '%s' "$token" >"$ETC/enroll.token.tmp")
      mv -f "$ETC/enroll.token.tmp" "$ETC/enroll.token"
      say "enrollment token stored for the agent (not shown)"
    fi
  fi

  if [[ $changed -eq 1 ]]; then say "service restart: yes"; else say "service restart: not needed"; fi
  if ! test_mode; then
    id mimas-node >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin mimas-node
    chown root: "$ETC"
    chown -R mimas-node: "$ETC/identity"
    if [[ -f "$ETC/enroll.token" ]]; then chown mimas-node: "$ETC/enroll.token"; fi
    systemctl daemon-reload
    systemctl enable mimas-node >/dev/null
    if [[ $changed -eq 1 ]]; then
      systemctl restart mimas-node
    else
      systemctl start mimas-node # no-op when already running
    fi
    say "check: systemctl status mimas-node"
  fi
}

cmd_rollback() {
  lock
  local cur prev
  cur=$(state_get current) prev=$(state_get previous)
  [[ -n "$prev" && -d "$OPT/releases/$prev" ]] || die "$E_PREFLIGHT" "no previous release to roll back to"
  switch_to "$prev"
  state_set "$prev" "$cur"
  say "service restart: yes"
  test_mode || systemctl restart mimas-node
  say "rolled back $cur → $prev"
}

cmd_uninstall() {
  local yes=0 purge=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --yes) yes=1; shift ;;
      --purge) purge=1; shift ;;
      *) usage ;;
    esac
  done
  # SSH/firewall settings belong to "net": the boot hook and the rollback timer
  # execute files in $NET_DIR, so uninstall never removes them.
  local net_st
  net_st=$(net_state_get status)
  ! net_open "$net_st" ||
    die "$E_NET" "a network change is pending: confirm it (net confirm) or undo it (net rollback) before uninstalling"
  say "uninstall plan:"
  say "  stop and disable service mimas-node"
  say "  remove $OPT, $UNIT, $STATE_DIR (except $NET_DIR)"
  if [[ $purge -eq 1 ]]; then
    say "  REMOVE node identity and configuration in $ETC (--purge): the node must be re-enrolled"
  else
    say "  keep $ETC (node identity); add --purge to remove it"
  fi
  if [[ -n "$net_st" ]]; then say "  keep SSH/firewall settings managed by 'net' ($NET_DIR, $FW_FILE, $SSH_DROPIN)"; fi
  [[ $yes -eq 1 ]] || { say "nothing changed; repeat with --yes to proceed"; exit "$E_USAGE"; }
  if ! test_mode; then
    systemctl disable --now mimas-node 2>/dev/null || true
  fi
  rm -rf -- "${OPT:?}" "$UNIT"
  if [[ -d "$STATE_DIR" ]]; then
    find "${STATE_DIR:?}" -mindepth 1 -maxdepth 1 ! -name net -exec rm -rf -- {} +
    rmdir -- "$STATE_DIR" 2>/dev/null || true
  fi
  if [[ $purge -eq 1 && -d "$ETC" ]]; then
    find "${ETC:?}" -mindepth 1 -maxdepth 1 ! -name firewall.nft -exec rm -rf -- {} +
    rmdir -- "$ETC" 2>/dev/null || true
  fi
  test_mode || systemctl daemon-reload
  say "uninstalled"
}

# ---------------------------------------------------------------- network transaction
# Live files (under MIMAS_ROOT in tests):
#   /etc/ssh/sshd_config.d/10-mimas-node.conf   sshd settings (10- is read before cloud-init's 50-)
#   /etc/mimas-node/firewall.nft                committed firewall, loaded at boot
#   /etc/systemd/system/mimas-net-boot.service  boot hook: undoes a pending change, loads the committed firewall
# nftables: only the own table "inet mimas_node" is created, replaced or deleted.
#
# apply:   validate rules (nft -c) → back up → arm timer → sshd drop-in (old AND
#          new port) → sshd -t → reload ssh → firewall (old AND new port) → check
#          sshd listens on the new port. Any failure → immediate rollback.
# confirm: only from a NEW SSH session on the new port: close the old port,
#          save the firewall for boot, disarm the timer.
# rollback (timer, manual, boot): restore every backed-up file and the table.
NET_DIR="$STATE_DIR/net"
NET_STATE="$NET_DIR/state"
NET_BACKUP="$NET_DIR/backup"
NET_CAND="$NET_DIR/candidate"
NET_SELF="$NET_DIR/mimas-node-install.sh"
SSH_DROPIN="$ROOT/etc/ssh/sshd_config.d/10-mimas-node.conf"
FW_FILE="$ETC/firewall.nft"
BOOT_UNIT="$ROOT/etc/systemd/system/mimas-net-boot.service"
NFT_FAMILY=inet NFT_NAME=mimas_node
TIMER_UNIT=mimas-net-rollback
NET_FILES=("$SSH_DROPIN" "$FW_FILE" "$BOOT_UNIT")
N_OLD="" N_NEW="" N_ALLOW="" N_PWD="" N_SESSION="" N_MODE=""

valid_port() { [[ "$1" =~ ^[1-9][0-9]{0,4}$ ]] && (($1 <= 65535)); }
words() { tr ' ' '\n' <<<"$*" | sed '/^$/d' | sort -un | paste -sd' ' -; } # unique, sorted

net_preflight() {
  if ! test_mode && [[ "$EUID" -ne 0 ]]; then die "$E_PREFLIGHT" "run as root (sudo)"; fi
  for t in sshd nft systemctl systemd-run ss flock; do
    command -v "$t" >/dev/null || die "$E_PREFLIGHT" "missing tool: $t"
  done
}

net_lock() { # waits: the timer's rollback must not give up while confirm runs
  mkdir -p "$NET_DIR"
  chmod 0700 "$NET_DIR"
  exec 8>"$NET_DIR/.lock"
  flock -w 120 8 || die "$E_NET" "another network change is still running"
}

net_state_get() { [[ -f "$NET_STATE" ]] && awk -v k="$1" 'index($0, k "=") == 1 {print substr($0, length(k) + 2)}' "$NET_STATE" || true; }
net_state_load() {
  N_OLD=$(net_state_get old_ports) N_NEW=$(net_state_get new_port) N_ALLOW=$(net_state_get allow)
  N_PWD=$(net_state_get password_login) N_SESSION=$(net_state_get session) N_MODE=$(net_state_get mode)
}
net_state_write() { # status reason
  local tmp="$NET_STATE.tmp"
  printf 'status=%s\nreason=%s\nold_ports=%s\nnew_port=%s\nallow=%s\npassword_login=%s\nsession=%s\nupdated=%s\n' \
    "$1" "$2" "$N_OLD" "$N_NEW" "$N_ALLOW" "$N_PWD" "$N_SESSION" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >"$tmp"
  mv -f "$tmp" "$NET_STATE"
}

ssh_ports_now() { { sshd -T 2>/dev/null || true; } | awk '$1 == "port" {print $2}' | sort -un | paste -sd' ' -; }

# SSH_CONNECTION of the calling session ("client_ip client_port server_ip
# server_port"). sudo drops it from the environment, so on a real system it is
# also looked up in the parent processes (root may read their environ).
session_conn() {
  local c=${SSH_CONNECTION:-} pid=$PPID
  if [[ -z "$c" ]] && ! test_mode; then
    while [[ "$pid" =~ ^[0-9]+$ && "$pid" -gt 1 ]]; do
      c=$(tr '\0' '\n' <"/proc/$pid/environ" 2>/dev/null | sed -n 's/^SSH_CONNECTION=//p' | head -n1) || c=""
      [[ -n "$c" ]] && break
      pid=$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d ' ') || break
    done
  fi
  printf '%s' "$c"
}

put_file() { # src dst mode — atomic replace
  mkdir -p "$(dirname "$2")"
  install -m "$3" "$1" "$2.mimas-tmp" && mv -f -- "$2.mimas-tmp" "$2"
}

render_dropin() { # "ports" password_login(keep|off)
  printf '# Managed by mimas-node-install.sh net (A0-04). Manual edits are lost on rollback.\n'
  local p
  for p in $1; do printf 'Port %s\n' "$p"; done
  if [[ "$2" == off ]]; then printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\n'; fi
}

nft_replace_header() { # makes "nft -f" replace the own table atomically, whether it exists or not
  printf 'table %s %s {\n}\ndelete table %s %s\n' "$NFT_FAMILY" "$NFT_NAME" "$NFT_FAMILY" "$NFT_NAME"
}

render_fw() { # "ssh ports" "allow list"
  local p a
  nft_replace_header
  printf 'table %s %s {\n\tchain input {\n\t\ttype filter hook input priority filter; policy drop;\n' "$NFT_FAMILY" "$NFT_NAME"
  printf '\t\tct state established,related accept\n\t\tct state invalid drop\n\t\tiif "lo" accept\n'
  printf '\t\tmeta l4proto { icmp, ipv6-icmp } accept\n'
  for p in $1; do printf '\t\ttcp dport %s accept comment "mimas: ssh"\n' "$p"; done
  for a in $2; do printf '\t\t%s dport %s accept comment "mimas: service"\n' "${a%%:*}" "${a#*:}"; done
  printf '\t}\n}\n'
}

write_boot_unit() {
  mkdir -p "$(dirname "$BOOT_UNIT")"
  cat >"$BOOT_UNIT.tmp" <<'EOF'
[Unit]
Description=Mimas: undo an unconfirmed SSH/firewall change or load the committed firewall
DefaultDependencies=no
After=local-fs.target
Before=network-pre.target ssh.socket ssh.service
Wants=network-pre.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/var/lib/mimas-node/net/mimas-node-install.sh net boot

[Install]
WantedBy=sysinit.target
EOF
  mv -f "$BOOT_UNIT.tmp" "$BOOT_UNIT"
}

ssh_reload() {
  systemctl daemon-reload || return 1
  if systemctl is-active --quiet ssh.socket; then
    # Ubuntu 23.10+: the listening port belongs to ssh.socket, regenerated
    # from sshd_config on daemon-reload. Existing sessions survive.
    systemctl restart ssh.socket
  else
    systemctl reload ssh.service
  fi
}

wait_listening() { # port [tries]
  local i n=${2:-${MIMAS_NET_LISTEN_WAIT:-10}}
  for ((i = 0; i < n; i++)); do
    if ss -Hltn | awk -v p=":$1" 'substr($4, length($4) - length(p) + 1) == p {f = 1} END {exit !f}'; then return 0; fi
    if ((i + 1 < n)); then sleep 1; fi
  done
  return 1
}

arm_timer() { # seconds [boot]
  # Restart=on-failure without a start limit: if the rollback itself fails,
  # systemd keeps retrying it every 15 s until it succeeds.
  # At boot (inside mimas-net-boot.service) nothing may wait for a job: a
  # timer's start job waits for sysinit.target, which waits for this unit.
  local nb=()
  if [[ "${2:-}" == boot ]]; then nb=(--no-block); fi
  systemctl "${nb[@]}" stop "$TIMER_UNIT.timer" >/dev/null 2>&1 || true
  systemctl reset-failed "$TIMER_UNIT.service" "$TIMER_UNIT.timer" >/dev/null 2>&1 || true
  systemd-run "${nb[@]}" --quiet --unit="$TIMER_UNIT" --on-active="${1}s" --timer-property=AccuracySec=1s \
    --property=Restart=on-failure --property=RestartSec=15s --property=StartLimitIntervalSec=0 \
    --description="Mimas: undo unconfirmed SSH/firewall change" \
    "$NET_SELF" net rollback --reason timeout >/dev/null
}
disarm_timer() { systemctl stop "$TIMER_UNIT.timer" >/dev/null 2>&1 || true; }

net_backup() {
  local i
  rm -rf -- "$NET_BACKUP"
  mkdir -p "$NET_BACKUP"
  for i in "${!NET_FILES[@]}"; do
    if [[ -e "${NET_FILES[$i]}" ]]; then cp -p -- "${NET_FILES[$i]}" "$NET_BACKUP/file.$i"; fi
  done
  nft list table "$NFT_FAMILY" "$NFT_NAME" >"$NET_BACKUP/table.nft" 2>/dev/null || rm -f "$NET_BACKUP/table.nft"
}

restore_file() { # index in NET_FILES: back to the backed-up copy, or removed if there was none
  local f=${NET_FILES[$1]}
  if [[ -e "$NET_BACKUP/file.$1" ]]; then
    cp -p -- "$NET_BACKUP/file.$1" "$f.mimas-tmp" && mv -f -- "$f.mimas-tmp" "$f"
  else
    if [[ "$f" == "$BOOT_UNIT" && -e "$f" ]]; then systemctl disable mimas-net-boot.service >/dev/null 2>&1 || true; fi
    rm -f -- "$f"
  fi
}

net_restore() { # [boot] — best effort: every step is attempted; returns 1 if any failed
  local i f rc=0 boot=${1:-}
  # firewall first: it is the more likely cause of a lockout
  if [[ -f "$NET_BACKUP/table.nft" ]]; then
    { nft_replace_header; cat "$NET_BACKUP/table.nft"; } >"$NET_DIR/restore.nft"
    nft -f "$NET_DIR/restore.nft" || rc=1
  elif nft list table "$NFT_FAMILY" "$NFT_NAME" >/dev/null 2>&1; then
    nft delete table "$NFT_FAMILY" "$NFT_NAME" || rc=1
  fi
  for i in "${!NET_FILES[@]}"; do restore_file "$i" || rc=1; done
  # early in boot /run/sshd (normally made by ssh.service) does not exist yet,
  # and without it "sshd -t" fails on any configuration
  if [[ "$boot" == boot && ! -d "$ROOT/run/sshd" ]]; then mkdir -p -m 0755 "$ROOT/run/sshd"; fi
  sshd -t >/dev/null 2>&1 || say "WARNING: the restored sshd configuration does not pass 'sshd -t'"
  if [[ "$boot" == boot ]]; then
    # Inside mimas-net-boot.service (ordered before ssh.socket): never wait for
    # an ssh job here — it would wait for this unit. daemon-reload regenerates
    # ssh.socket from the restored config before it starts.
    systemctl daemon-reload || rc=1
  else
    ssh_reload || rc=1
  fi
  return "$rc"
}

net_open() { [[ "$1" == pending || "$1" == rollback-incomplete ]]; } # a transaction still to finish

# Public TCP/UDP listeners that the new firewall will drop (loopback ignored).
blocked_listeners() { # "ssh ports" "allow list"
  local allowed="" p a
  for p in $1; do allowed+=" tcp/$p"; done
  for a in $2; do allowed+=" ${a%%:*}/${a#*:}"; done
  {
    ss -Hltn | awk '{print "tcp", $4}'
    ss -Hlun | awk '{print "udp", $4}'
  } 2>/dev/null | awk -v allowed="$allowed " '
    { addr = $2; port = addr; sub(/.*:/, "", port); host = substr(addr, 1, length(addr) - length(port) - 1)
      if (host ~ /^127\./ || host == "[::1]" || host ~ /%lo$/) next
      key = $1 "/" port
      if (index(allowed, " " key " ") || seen[key]++) next
      printf "%s ", key }'
}

net_fail() { # reason — called after the timer is armed
  say "ERROR: $1 — rolling back now"
  if net_restore; then
    net_state_write rolled-back "$1"
    disarm_timer
    die "$E_NET" "$1; the previous SSH/firewall state was restored (rolled back)"
  fi
  net_state_write rollback-incomplete "$1; immediate rollback incomplete"
  die "$E_NET" "$1; immediate rollback was INCOMPLETE — the rollback timer stays armed and will retry; keep this session open"
}

cmd_net_apply() {
  local ssh_port="" allow=() pwd=keep secs=120 a
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --ssh-port)
        ssh_port=${2:-}
        valid_port "$ssh_port" || die "$E_USAGE" "invalid --ssh-port '$ssh_port'"
        shift 2 ;;
      --allow)
        a=${2:-}
        { [[ "$a" =~ ^(tcp|udp):([0-9]+)$ ]] && valid_port "${BASH_REMATCH[2]}"; } ||
          die "$E_USAGE" "invalid --allow '$a' (expected tcp:PORT or udp:PORT)"
        allow+=("$a")
        shift 2 ;;
      --no-password-login) pwd=off; shift ;;
      --rollback-after)
        secs=${2:-}
        { [[ "$secs" =~ ^[0-9]+$ ]] && ((secs >= 30 && secs <= 900)); } ||
          die "$E_USAGE" "--rollback-after must be 30..900 seconds"
        shift 2 ;;
      *) usage ;;
    esac
  done
  [[ -f "${BASH_SOURCE[0]}" ]] || die "$E_USAGE" "run the installer from a file, not from a pipe (the rollback timer needs a copy)"
  net_preflight
  net_lock
  ! net_open "$(net_state_get status)" ||
    die "$E_NET" "a network change is already pending: confirm it (net confirm) or undo it (net rollback) first"

  local cur conn pending blocked p
  cur=$(ssh_ports_now)
  [[ -n "$cur" ]] || die "$E_NET" "cannot read the current sshd ports (sshd -T)"
  if [[ -n "$ssh_port" && " $cur " != *" $ssh_port "* ]] && wait_listening "$ssh_port" 1; then
    die "$E_NET" "port $ssh_port is already in use by another service; nothing changed"
  fi
  conn=$(session_conn)
  N_SESSION=$conn
  N_NEW=${ssh_port:-$cur} # without --ssh-port every current sshd port is kept
  N_OLD=$(words "$cur" "$(awk '{print $4}' <<<"$conn")")
  N_ALLOW="${allow[*]}"
  N_PWD=$pwd
  pending=$(words "$N_OLD" "$N_NEW")

  rm -rf -- "$NET_CAND"
  mkdir -p "$NET_CAND"
  render_dropin "$pending" "$N_PWD" >"$NET_CAND/dropin.pending"
  render_dropin "$N_NEW" "$N_PWD" >"$NET_CAND/dropin.final"
  render_fw "$pending" "$N_ALLOW" >"$NET_CAND/fw.pending"
  render_fw "$N_NEW" "$N_ALLOW" >"$NET_CAND/fw.final"
  { nft -c -f "$NET_CAND/fw.pending" && nft -c -f "$NET_CAND/fw.final"; } ||
    die "$E_NET" "firewall rules rejected by 'nft -c'; nothing changed"
  blocked=$(blocked_listeners "$pending" "$N_ALLOW")
  [[ -z "$blocked" ]] ||
    say "WARNING: these services listen on public addresses and will be BLOCKED by the new firewall: ${blocked% } (add --allow PROTO:PORT to keep them reachable)"

  N_MODE=apply
  net_begin "$secs"
  say "applied (NOT yet confirmed): sshd ports $pending, firewall allows ssh $pending${N_ALLOW:+ and $N_ALLOW}"
  net_confirm_hint "$secs"
}

# The live part shared by apply and remove. Candidates are in $NET_CAND:
# dropin.pending (always), fw.pending (absent = no Mimas table while pending).
net_begin() { # seconds
  local p
  net_backup
  install -m 0700 "${BASH_SOURCE[0]}" "$NET_SELF" # stable copy for the timer and the boot unit
  net_state_write pending "arming rollback timer"
  # Both safety nets exist before the first live change: the boot hook (a
  # reboot loses the transient timer) and the timer (a lost session).
  write_boot_unit
  if ! systemctl enable mimas-net-boot.service >/dev/null 2>&1 || ! arm_timer "$1"; then
    restore_file 2 || true
    net_state_write failed "boot hook or rollback timer could not be set up"
    die "$E_NET" "cannot set up the boot hook or the rollback timer (systemd-run); nothing changed"
  fi
  say "rollback timer armed: the change is undone in ${1}s unless confirmed"

  # ---- live changes start here; every failure rolls back immediately
  put_file "$NET_CAND/dropin.pending" "$SSH_DROPIN" 0644 || net_fail "cannot write $SSH_DROPIN"
  sshd -t || net_fail "sshd rejected the new configuration (sshd -t)"
  ssh_reload || net_fail "ssh could not be reloaded"
  nft_put "$NET_CAND/fw.pending" || net_fail "the firewall could not be applied"
  for p in $N_NEW; do wait_listening "$p" || net_fail "sshd is not listening on port $p"; done
  net_state_write pending "waiting for confirmation"
}

net_confirm_hint() { # seconds
  say "KEEP THIS SESSION OPEN. Within ${1}s open a NEW SSH connection to port ${N_NEW// / or } and run there:"
  say "  sudo $NET_SELF net confirm"
  say "If the new connection does not work, do nothing: the change is undone automatically."
}

nft_put() { # candidate file: apply it, or (absent) remove the Mimas table
  if [[ -f "$1" ]]; then
    nft -f "$1"
  elif nft list table "$NFT_FAMILY" "$NFT_NAME" >/dev/null 2>&1; then
    nft delete table "$NFT_FAMILY" "$NFT_NAME"
  fi
}

# Ports sshd would listen on without the Mimas drop-in: the main config with
# every other drop-in, checked by sshd itself on a copy.
base_ssh_ports() {
  local main="$ROOT/etc/ssh/sshd_config" dir="$ROOT/etc/ssh/sshd_config.d" tmp f
  [[ -f "$main" ]] || return 0
  tmp=$(mktemp -d "$NET_DIR/base.XXXXXX")
  mkdir "$tmp/d"
  for f in "$dir"/*.conf; do
    if [[ -e "$f" && "$f" != "$SSH_DROPIN" ]]; then cp -p -- "$f" "$tmp/d/"; fi
  done
  sed "s#/etc/ssh/sshd_config.d/#$tmp/d/#g" "$main" >"$tmp/sshd_config"
  { sshd -T -f "$tmp/sshd_config" 2>/dev/null || true; } | awk '$1 == "port" {print $2}' | sort -un | paste -sd' ' -
  rm -rf -- "$tmp"
}

cmd_net_remove() {
  local secs=120
  case "${1:-}" in
    "") ;;
    --rollback-after)
      secs=${2:-}
      { [[ "$secs" =~ ^[0-9]+$ ]] && ((secs >= 30 && secs <= 900)); } ||
        die "$E_USAGE" "--rollback-after must be 30..900 seconds" ;;
    *) usage ;;
  esac
  [[ -f "${BASH_SOURCE[0]}" ]] || die "$E_USAGE" "run the installer from a file, not from a pipe (the rollback timer needs a copy)"
  net_preflight
  net_lock
  ! net_open "$(net_state_get status)" ||
    die "$E_NET" "a network change is already pending: confirm it (net confirm) or undo it (net rollback) first"
  if [[ ! -e "$SSH_DROPIN" && ! -e "$FW_FILE" ]] && ! nft list table "$NFT_FAMILY" "$NFT_NAME" >/dev/null 2>&1; then
    die "$E_NET" "nothing to remove: no Mimas SSH or firewall settings on this server"
  fi

  local cur base conn pending
  cur=$(ssh_ports_now)
  base=$(base_ssh_ports)
  [[ -n "$cur" && -n "$base" ]] || die "$E_NET" "cannot read the sshd ports with and without the Mimas settings (sshd -T)"
  conn=$(session_conn)
  N_MODE=remove N_SESSION=$conn N_NEW=$base N_ALLOW="" N_PWD=keep
  N_OLD=$(words "$cur" "$(awk '{print $4}' <<<"$conn")")
  pending=$(words "$N_OLD" "$N_NEW")

  rm -rf -- "$NET_CAND"
  mkdir -p "$NET_CAND"
  render_dropin "$pending" keep >"$NET_CAND/dropin.pending" # no dropin.final, fw.*: they go away
  net_begin "$secs"
  say "removing (NOT yet confirmed): sshd ports $pending until confirmed, then $N_NEW without Mimas settings; Mimas firewall table removed"
  net_confirm_hint "$secs"
}

cmd_net_confirm() {
  local console=0
  case "${1:-}" in
    "") ;;
    --from-console) console=1 ;;
    *) usage ;;
  esac
  net_preflight
  net_lock
  [[ "$(net_state_get status)" == pending ]] || die "$E_NET" "there is no pending network change to confirm"
  net_state_load
  if [[ $console -eq 0 ]]; then
    local conn sp
    conn=$(session_conn)
    sp=$(awk '{print $4}' <<<"$conn")
    [[ -n "$sp" ]] || die "$E_NET" "not in an SSH session: confirm from a NEW SSH connection to port $N_NEW (or use --from-console on the provider's console)"
    [[ " $N_NEW " == *" $sp "* ]] || die "$E_NET" "this session came in on port $sp; open a NEW SSH connection to port $N_NEW and confirm from there"
    [[ "$conn" != "$N_SESSION" ]] || die "$E_NET" "this is the session that applied the change; open a NEW SSH connection to port $N_NEW and confirm from there"
  fi

  # final candidates: absent dropin.final / fw.final mean "remove" (net remove)
  if [[ -f "$NET_CAND/dropin.final" ]]; then
    put_file "$NET_CAND/dropin.final" "$SSH_DROPIN" 0644 || net_fail "cannot write $SSH_DROPIN"
  else
    rm -f -- "$SSH_DROPIN" || net_fail "cannot remove $SSH_DROPIN"
  fi
  sshd -t || net_fail "sshd rejected the final configuration (sshd -t)"
  ssh_reload || net_fail "ssh could not be reloaded"
  nft_put "$NET_CAND/fw.final" || net_fail "the final firewall could not be applied"
  local p how
  for p in $N_NEW; do wait_listening "$p" || net_fail "sshd is not listening on port $p"; done
  how=confirmed
  if [[ $console -eq 1 ]]; then how="confirmed from the console"; fi
  if [[ -f "$NET_CAND/fw.final" ]]; then
    mkdir -p "$ETC"
    chmod 0755 "$ETC" # root-owned; firewall.nft itself is 0600
    put_file "$NET_CAND/fw.final" "$FW_FILE" 0600 || net_fail "cannot save $FW_FILE"
    net_state_write committed "$how"
    say "confirmed: sshd port $N_NEW, firewall allows ssh $N_NEW${N_ALLOW:+ and $N_ALLOW}; rollback timer disarmed"
  else
    rm -f -- "$FW_FILE" || net_fail "cannot remove $FW_FILE"
    systemctl disable mimas-net-boot.service >/dev/null 2>&1 || true
    rm -f -- "$BOOT_UNIT"
    net_state_write removed "$how"
    say "removed: no Mimas SSH or firewall settings left; sshd ports $N_NEW; rollback timer disarmed"
  fi
  disarm_timer
  local now
  now=$(ssh_ports_now)
  [[ "$now" == "$N_NEW" ]] || say "WARNING: sshd still reports ports '$now' — another sshd config file sets Port"
}

cmd_net_rollback() {
  local reason=manual
  case "${1:-}" in
    "") ;;
    --reason) reason=${2:-manual} ;;
    *) usage ;;
  esac
  net_preflight
  net_lock
  local st
  st=$(net_state_get status)
  if ! net_open "$st"; then
    say "nothing to roll back (network change status: ${st:-none})"
    return 0
  fi
  net_state_load
  if net_restore; then
    net_state_write rolled-back "$reason"
    disarm_timer
    say "rolled back ($reason): previous SSH and firewall settings restored"
  else
    net_state_write rollback-incomplete "rollback ($reason) incomplete"
    die "$E_NET" "rollback ($reason) INCOMPLETE; repeat 'net rollback' or use the provider's console"
  fi
}

cmd_net_status() {
  if [[ -f "$NET_STATE" ]]; then cat "$NET_STATE"; else say "no network change recorded"; fi
}

cmd_net_boot() { # from mimas-net-boot.service
  net_lock
  if net_open "$(net_state_get status)"; then
    net_state_load
    if net_restore boot; then
      net_state_write rolled-back "reboot before confirmation"
    else
      net_state_write rollback-incomplete "boot rollback incomplete"
      arm_timer 30 boot || say "WARNING: cannot arm a retry timer; run 'net rollback' or use the provider's console"
      die "$E_NET" "boot rollback incomplete; a retry is scheduled in 30s"
    fi
    say "unconfirmed change from before the reboot rolled back"
  elif [[ -f "$FW_FILE" ]]; then
    # the last confirmed firewall; after a rollback this is the one restored from the backup
    nft -f "$FW_FILE"
  fi
}

case "${1:-}" in
  install) shift; cmd_install "$@" ;;
  rollback) shift; cmd_rollback "$@" ;;
  uninstall) shift; cmd_uninstall "$@" ;;
  net)
    shift
    case "${1:-}" in
      apply) shift; cmd_net_apply "$@" ;;
      remove) shift; cmd_net_remove "$@" ;;
      confirm) shift; cmd_net_confirm "$@" ;;
      rollback) shift; cmd_net_rollback "$@" ;;
      status) shift; cmd_net_status ;;
      boot) shift; cmd_net_boot ;;
      *) usage ;;
    esac ;;
  *) usage ;;
esac
