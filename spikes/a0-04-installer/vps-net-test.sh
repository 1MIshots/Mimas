#!/usr/bin/env bash
# A0-04 — SSH/firewall transaction with automatic rollback on a real TEST VPS.
#
#   bash spikes/a0-04-installer/vps-net-test.sh <ssh-alias> --i-understand-this-is-a-test-vps [--with-reboot]
#
# Runs on YOUR computer with bash 4+ (Linux, Git Bash on Windows; on macOS
# install a newer bash, e.g. "brew install bash"), not on the server: only a
# connection from outside shows whether a NEW SSH login works.
# The server user needs passwordless sudo for the duration of the test.
#
# Safety: a "lifeline" SSH connection on port 22 is opened first and kept for
# the whole run; commands are sent through it one by one. Established
# connections are always accepted by the firewall, so the lifeline survives
# even the deliberate lockout in step 7. If anything goes wrong, the rollback
# timer restores access by itself; the provider's web console is the last resort.
#
# Steps:
#   1-5  SSH to port $MIMAS_TEST_PORT (default 2222), password login off,
#        tcp/443 open; confirm from a NEW connection; check from outside
#   6    SSH back to port 22 the same way
#   7    deliberate lockout: apply, block NEW connections to both ports, do not
#        confirm; after the timer access on port 22 must return by itself
#   8    (--with-reboot) reboot while a change is pending: the boot hook undoes it
#   9    net remove: not confirmed → timer restores the managed state; then
#        confirmed from the base port → no Mimas SSH/firewall settings left
#   end  remove everything the test created (table, drop-in, unit, state)
#
# Result: ./a0-04-net-results.md (no IP addresses or secrets inside).
set -uo pipefail

((BASH_VERSINFO[0] >= 4)) || { echo "bash 4 or newer is required (this is bash $BASH_VERSION); on macOS: brew install bash"; exit 2; }
H=${1:-}
[[ -n "$H" && "${2:-}" == "--i-understand-this-is-a-test-vps" ]] || {
  echo "usage: bash $0 <ssh-alias> --i-understand-this-is-a-test-vps [--with-reboot]"; exit 2; }
REBOOT=0
[[ "${3:-}" == "--with-reboot" ]] && REBOOT=1
NEW=${MIMAS_TEST_PORT:-2222}
T=60 # rollback timer for every step, seconds
HERE=$(cd "$(dirname "$0")" && pwd)
INSTALLER="$HERE/../../installer/mimas-node-install.sh"
[[ -f "$INSTALLER" ]] || { echo "installer not found at $INSTALLER"; exit 2; }
# shellcheck disable=SC2088 # expanded by the remote shell, on purpose
INST='~/mimas-a0-04-net/mimas-node-install.sh'
SSHO=(-o BatchMode=yes -o ConnectTimeout=8 -o ServerAliveInterval=5 -o ServerAliveCountMax=6)

R=./a0-04-net-results.md
: >"$R"
rec() { printf '%s\n' "$*" | tee -a "$R"; }
FAILS=0
check() { # step description expected(ok|fail) exit-code [details]
  local got=fail
  [[ "$4" -eq 0 ]] && got=ok
  if [[ "$got" == "$3" ]]; then rec "| $1 | $2 | PASS${5:+ — $5} |"
  else rec "| $1 | $2 | **FAIL** (expected $3, got $got)${5:+ — $5} |"; FAILS=$((FAILS + 1)); fi
}

# ---- the lifeline: one long-lived connection, commands sent through stdin
LIFE_PID=""
open_life() {
  coproc LIFE { ssh "${SSHO[@]}" -T -p 22 "$H" 'exec bash -s' 2>&1; }
  LIFE_PID=$LIFE_PID
  life true
}
life() { # run a command through the lifeline; prints its output, returns its exit code
  local m="__mimas_done_${RANDOM}${RANDOM}" line
  [[ -n "${LIFE[1]:-}" ]] || return 255
  printf '%s\necho "%s $?"\n' "$*" "$m" 1>&"${LIFE[1]}" || return 255
  while IFS= read -r -t 120 line <&"${LIFE[0]}"; do
    if [[ "$line" == "$m "* ]]; then return "${line#"$m "}"; fi
    printf '%s\n' "$line"
  done
  return 255
}
fresh() { local p=$1; shift; ssh "${SSHO[@]}" -o ControlPath=none -p "$p" "$H" "$@"; } # a NEW connection
net() { life "sudo -n $INST net $* 2>&1"; }
# No pipelines with life(): the coprocess file descriptors are not available
# to the subshell of a pipeline element ("Bad file descriptor").
state_field() { local s; s=$(life "sudo -n $INST net status 2>/dev/null"); sed -n "s/^$1=//p" <<<"$s"; }
status() { state_field status; }
reason() { state_field reason; }
trap '[[ -n "${LIFE_PID:-}" ]] && kill "$LIFE_PID" 2>/dev/null' EXIT

# ---- preflight (nothing is changed yet)
scp -q "${SSHO[@]}" -P 22 "$INSTALLER" "$H:/tmp/mimas-node-install.sh" || { echo "cannot copy the installer"; exit 2; }
open_life || { echo "cannot open the lifeline connection on port 22"; exit 2; }
life "mkdir -p ~/mimas-a0-04-net && install -m 0755 /tmp/mimas-node-install.sh $INST && rm -f /tmp/mimas-node-install.sh" || exit 2
life 'sudo -n true' || { echo "passwordless sudo is required on the test server for this test"; exit 2; }
[[ "$(status)" != pending ]] || { echo "a network change is already pending on the server; run 'net rollback' there first"; exit 2; }

rec "# A0-04 SSH/firewall transaction — results (real VPS)"
rec ""
rec "- Date (UTC): $(date -u +%Y-%m-%dT%H:%M:%SZ)"
rec "- Server: test-vps-1, $(life '. /etc/os-release; echo "$PRETTY_NAME, kernel $(uname -r), $(uname -m)"')"
rec "- $(life 'sshd -V 2>&1 | head -n1'); $(life 'nft --version'); systemd $(life 'systemctl --version | head -n1 | cut -d" " -f2')"
rec "- ssh.socket: $(life 'systemctl is-active ssh.socket'); new port: $NEW; rollback timer: ${T}s"
rec ""
rec "| Step | Check | Result |"
rec "|---|---|---|"

# ---- 1-5: SSH to the new port, password login off, 443 open
net apply --ssh-port "$NEW" --allow tcp:443 --no-password-login --rollback-after "$T" >/dev/null
check 1 "apply --ssh-port $NEW --allow tcp:443 --no-password-login" ok $? "status $(status)"
fresh 22 true; check 2a "while pending: NEW connection on old port 22" ok $?
fresh "$NEW" true; check 2b "while pending: NEW connection on port $NEW" ok $?
net confirm >/dev/null; check 3a "confirm through the lifeline (old port 22) is refused" fail $?
fresh "$NEW" "sudo -n $INST net confirm" >/dev/null 2>&1; check 3b "confirm via sudo from a NEW connection on port $NEW" ok $? "status $(status)"
fresh 22 true 2>/dev/null; check 4a "after confirm: port 22 closed for NEW connections" fail $?
fresh "$NEW" true; check 4b "after confirm: port $NEW open" ok $?
life true; check 4c "lifeline (established on port 22) still alive" ok $?
out=$(ssh -o BatchMode=yes -o ConnectTimeout=8 -o ControlPath=none -o PubkeyAuthentication=no \
  -o PreferredAuthentications=password,keyboard-interactive -p "$NEW" "$H" true 2>&1)
code=$?
[[ $code -ne 0 && "$out" == *"Permission denied (publickey)"* ]]
check 5 "password login not offered by the server" ok $? "$(grep -o 'Permission denied ([^)]*)' <<<"$out" | head -n1)"

# ---- 6: back to port 22
fresh "$NEW" "sudo -n $INST net apply --ssh-port 22 --rollback-after $T" >/dev/null 2>&1; check 6a "apply --ssh-port 22 (from port $NEW)" ok $?
fresh 22 "sudo -n $INST net confirm" >/dev/null 2>&1; check 6b "confirm from a NEW connection on port 22" ok $?
fresh "$NEW" true 2>/dev/null; check 6c "port $NEW closed again" fail $?

# ---- 7: deliberate lockout, no confirm → the timer must restore access
net apply --ssh-port "$NEW" --rollback-after "$T" >/dev/null; check 7a "apply --ssh-port $NEW" ok $?
life "sudo -n nft insert rule inet mimas_node input ct state new tcp dport '{ 22, $NEW }' drop"
check 7b "simulate a broken firewall: drop NEW connections to 22 and $NEW" ok $?
fresh 22 true 2>/dev/null; check 7c "locked out: NEW connection on port 22" fail $?
fresh "$NEW" true 2>/dev/null; check 7d "locked out: NEW connection on port $NEW" fail $?
life true; check 7e "lifeline survives the lockout" ok $?
echo "waiting $((T + 15))s for the rollback timer..."
sleep $((T + 15))
fresh 22 true; check 7f "after the timer: NEW connection on port 22 works again" ok $?
fresh "$NEW" true 2>/dev/null; check 7g "after the timer: port $NEW closed" fail $?
[[ "$(status)" == rolled-back ]]; check 7h "status rolled-back" ok $? "reason: $(reason)"

# ---- 8: reboot while pending (optional)
if [[ $REBOOT -eq 1 ]]; then
  net apply --ssh-port "$NEW" --rollback-after 900 >/dev/null; check 8a "apply with a 900s timer" ok $?
  life 'sudo -n systemctl reboot' >/dev/null 2>&1 || true
  kill "$LIFE_PID" 2>/dev/null
  echo "waiting for the server to come back on port 22..."
  sleep 30
  up=1
  for _ in $(seq 1 30); do if fresh 22 true 2>/dev/null; then up=0; break; fi; sleep 10; done
  check 8b "server back after reboot, NEW connection on port 22" ok $up
  open_life || { echo "cannot reopen the lifeline after reboot"; exit 1; }
  [[ "$(status)" == rolled-back ]]; check 8c "boot hook rolled the pending change back" ok $? "reason: $(reason)"
  fresh "$NEW" true 2>/dev/null; check 8d "port $NEW closed after reboot" fail $?
fi

# ---- 9: net remove — first not confirmed (timer restores), then confirmed
fresh 22 "sudo -n $INST net apply --ssh-port $NEW --allow tcp:443 --rollback-after $T" >/dev/null 2>&1; check 9a "apply --ssh-port $NEW (managed state for remove)" ok $?
fresh "$NEW" "sudo -n $INST net confirm" >/dev/null 2>&1; check 9b "confirm on $NEW" ok $?
fresh "$NEW" "sudo -n $INST net remove --rollback-after $T" >/dev/null 2>&1; check 9c "net remove from port $NEW" ok $?
fresh 22 true; check 9d "while remove pending: base port 22 open" ok $?
echo "waiting $((T + 15))s for the rollback timer..."
sleep $((T + 15))
fresh "$NEW" true; check 9e "remove not confirmed → managed port $NEW back" ok $?
fresh 22 true 2>/dev/null; check 9f "remove not confirmed → port 22 closed again" fail $?
fresh "$NEW" "sudo -n $INST net remove --rollback-after $T" >/dev/null 2>&1; check 9g "net remove again" ok $?
fresh 22 "sudo -n $INST net confirm" >/dev/null 2>&1; check 9h "confirm remove from a NEW connection on base port 22" ok $?
fresh "$NEW" true 2>/dev/null; check 9i "after remove: port $NEW closed" fail $?
life 'test ! -e /etc/ssh/sshd_config.d/10-mimas-node.conf && ! sudo -n nft list table inet mimas_node >/dev/null 2>&1 && ! test -e /etc/systemd/system/mimas-net-boot.service'
check 9j "after remove: no Mimas drop-in, nft table or boot unit" ok $?
[[ "$(status)" == removed ]]; check 9k "status removed" ok $?

# ---- cleanup: remove everything the test created
life 'sudo -n sh -c "nft delete table inet mimas_node 2>/dev/null; systemctl disable mimas-net-boot.service 2>/dev/null; rm -f /etc/ssh/sshd_config.d/10-mimas-node.conf /etc/systemd/system/mimas-net-boot.service /etc/mimas-node/firewall.nft; rmdir /etc/mimas-node 2>/dev/null; rm -rf /var/lib/mimas-node/net; rmdir /var/lib/mimas-node 2>/dev/null; systemctl daemon-reload; systemctl restart ssh.socket 2>/dev/null || systemctl reload ssh.service"; true'
fresh 22 true; check end "cleanup done, NEW connection on port 22" ok $?

rec ""
rec "Failed checks: $FAILS"
echo
echo "Results saved to $R — send its contents back."
[[ $FAILS -eq 0 ]]
