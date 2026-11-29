#!/usr/bin/env bash
# A0-04 Installer — part 2 on a real TEST VPS (systemd, real service, real user).
#
#   sudo bash spikes/a0-04-installer/vps-test.sh --i-understand-this-is-a-test-vps
#
# What it does: creates a throw-away signing key with openssl, builds a dummy
# agent (a shell script that only sleeps), signs releases 0.1.0 and 0.2.0, then
# runs the real installer: install, re-run, tampered manifest, upgrade,
# rollback, uninstall. It does NOT touch SSH, the firewall or other services.
# At the end everything it installed is removed again.
#
# Result: ~/mimas-a0-04/results.md — send its contents back (no secrets inside).
set -euo pipefail

[[ "${1:-}" == "--i-understand-this-is-a-test-vps" ]] || {
  echo "Run only on a TEST server:  sudo bash $0 --i-understand-this-is-a-test-vps"; exit 2; }
[[ $EUID -eq 0 ]] || { echo "run as root (sudo)"; exit 2; }
command -v systemctl >/dev/null || { echo "systemd is required"; exit 2; }
for t in openssl curl sha256sum; do command -v $t >/dev/null || { echo "missing $t: apt-get install -y $t"; exit 2; }; done

HERE=$(cd "$(dirname "$0")" && pwd)
INSTALLER="$HERE/../../installer/mimas-node-install.sh"
[[ -f "$INSTALLER" ]] || { echo "installer not found at $INSTALLER (run from the repository)"; exit 2; }
W="$HOME/mimas-a0-04"
rm -rf "$W"; mkdir -p "$W/dist" "$W/keys"; chmod 700 "$W/keys"
R="$W/results.md"
: >"$R"
rec() { printf '%s\n' "$*" >>"$R"; }
row() { rec "| $1 | $2 |"; }

case "$(uname -m)" in x86_64) ARCH=linux-amd64 ;; aarch64) ARCH=linux-arm64 ;; *) echo "unsupported arch"; exit 2 ;; esac

rec "# A0-04 results (real VPS)"
rec ""
rec "- Date (UTC): $(date -u +%Y-%m-%dT%H:%M:%SZ)"
rec "- Host: $(. /etc/os-release && echo "$PRETTY_NAME"), kernel $(uname -r), $ARCH, systemd $(systemctl --version | head -1 | awk '{print $2}')"
rec "- OpenSSL: $(openssl version)"
rec ""
rec "| Check | Result |"
rec "|---|---|"

# ---- throw-away release key and two signed releases (same format as mimas-release)
openssl genpkey -algorithm ed25519 -out "$W/keys/release.pem" 2>/dev/null
PUB=$(openssl pkey -in "$W/keys/release.pem" -pubout -outform DER 2>/dev/null | base64 -w0)

publish() { # version
  local v=$1 art="mimas-node-$1-$ARCH"
  # dummy agent: records which writes the hardened unit allows, whether it may
  # bind port 443, then sleeps
  cat >"$W/dist/$art" <<EOF
#!/bin/sh
# dummy agent $v for A0-04
r=/var/lib/mimas-node/agent/selftest
{
  echo "uid \$(id -u) caps \$(grep CapEff /proc/self/status | cut -f2)"
  for p in /var/lib/mimas-node/agent/w /etc/mimas-node/identity/w /var/lib/mimas-node/w /var/lib/mimas-node/net/w /etc/mimas-node/w /etc/w /opt/mimas-node/w /usr/local/w; do
    # touch, not ": >": a failed redirection of a special builtin ends sh
    if touch "\$p" 2>/dev/null; then echo "write \$p allowed"; rm -f "\$p"; else echo "write \$p denied"; fi
  done
  if command -v python3 >/dev/null; then
    python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 443)); print("bind 443 allowed")' 2>/dev/null || echo "bind 443 denied"
  fi
} >"\$r" 2>&1
while true; do sleep 3600; done
EOF
  local sum; sum=$(sha256sum "$W/dist/$art" | awk '{print $1}')
  printf 'mimas-manifest v1\nproduct mimas-node\nversion %s\nchannel stable\nartifact %s %s %s\n' "$v" "$ARCH" "$sum" "$art" >"$W/dist/manifest-$v"
  openssl pkeyutl -sign -inkey "$W/keys/release.pem" -rawin -in "$W/dist/manifest-$v" -out "$W/dist/manifest-$v.sig"
}
publish 0.1.0
publish 0.2.0
# Tampered: change one byte of a signed manifest.
cp "$W/dist/manifest-0.2.0" "$W/dist/manifest-evil"; cp "$W/dist/manifest-0.2.0.sig" "$W/dist/manifest-evil.sig"
sed -i 's/channel stable/channel beta/' "$W/dist/manifest-evil"

inst() { bash "$INSTALLER" "$@" >>"$W/installer.log" 2>&1; }
running_version() { readlink /opt/mimas-node/current | sed 's#releases/##'; }
active() { systemctl is-active mimas-node 2>/dev/null || true; }
pid() { systemctl show -p MainPID --value mimas-node; }

# 1. fresh install
if inst install --manifest "file://$W/dist/manifest-0.1.0" --trusted-key "$PUB" --token "test-token-not-real"; then
  sleep 2
  row "1 fresh install 0.1.0" "ok; service $(active); version $(running_version); user mimas-node: $(id -u mimas-node >/dev/null 2>&1 && echo exists || echo MISSING)"
else
  row "1 fresh install 0.1.0" "FAILED — see installer.log"; fi
row "1b token file permissions" "$(stat -c '%a %U' /etc/mimas-node/enroll.token 2>/dev/null || echo missing)"
row "1c token printed to log?" "$(grep -q test-token-not-real "$W/installer.log" && echo YES-BAD || echo no)"
st=/var/lib/mimas-node/agent/selftest
expect_allowed="/var/lib/mimas-node/agent/w /etc/mimas-node/identity/w"
bad=""
for p in $expect_allowed; do grep -qx "write $p allowed" "$st" 2>/dev/null || bad+=" $p:not-writable"; done
for p in /var/lib/mimas-node/w /var/lib/mimas-node/net/w /etc/mimas-node/w /etc/w /opt/mimas-node/w /usr/local/w; do
  grep -qx "write $p denied" "$st" 2>/dev/null || bad+=" $p:WRITABLE"
done
row "1d agent writes: own dirs only" "${bad:-ok (own state and identity writable; installer state, net/, /etc, /opt, /usr denied)}"
row "1e agent: uid, bind 443" "$(head -n1 "$st" 2>/dev/null); $(grep -o 'bind 443 [a-z]*' "$st" 2>/dev/null || echo 'python3 missing')"
row "1f ownership" "$(stat -c '%U %n' /var/lib/mimas-node /var/lib/mimas-node/agent /etc/mimas-node /etc/mimas-node/identity 2>/dev/null | tr '\n' ' ')"
row "1g systemd-analyze verify" "$(systemd-analyze verify /etc/systemd/system/mimas-node.service 2>&1 | grep -c . | sed 's/^0$/no warnings/')"
PID1=$(pid)

# 2. re-run without changes: must not restart
inst install --manifest "file://$W/dist/manifest-0.1.0" --trusted-key "$PUB" || true
row "2 re-run same version" "service $(active); restarted: $([[ "$(pid)" == "$PID1" ]] && echo no || echo YES)"

# 3. tampered manifest
if inst install --manifest "file://$W/dist/manifest-evil" --trusted-key "$PUB"; then
  row "3 tampered manifest" "ACCEPTED — BAD"
else
  row "3 tampered manifest" "refused; still running $(running_version), service $(active), restarted: $([[ "$(pid)" == "$PID1" ]] && echo no || echo YES)"; fi

# 4. upgrade
inst install --manifest "file://$W/dist/manifest-0.2.0" --trusted-key "$PUB" || true
sleep 2
row "4 upgrade to 0.2.0" "version $(running_version), service $(active)"

# 5. downgrade by replaying the old signed manifest
if inst install --manifest "file://$W/dist/manifest-0.1.0" --trusted-key "$PUB"; then
  row "5 replay old manifest" "DOWNGRADED — BAD"
else
  row "5 replay old manifest" "refused; version $(running_version)"; fi

# 6. rollback
inst rollback || true
sleep 2
row "6 rollback" "version $(running_version), service $(active)"

# 7. systemd hardening score (lower is better)
row "7 systemd-analyze security" "$(systemd-analyze security mimas-node 2>/dev/null | tail -1 | sed 's/→ Overall exposure level for mimas-node.service: //' || echo n/a)"

# 8. reboot-safety: unit enabled
row "8 enabled at boot" "$(systemctl is-enabled mimas-node 2>/dev/null || true)"

# 9. uninstall without and with confirmation
if inst uninstall; then row "9a uninstall without --yes" "PROCEEDED — BAD"; else row "9a uninstall without --yes" "only showed the plan; service $(active)"; fi
inst uninstall --yes --purge || true
row "9b uninstall --yes --purge" "service: $(active || true); files left: $(ls -d /opt/mimas-node /etc/systemd/system/mimas-node.service /etc/mimas-node 2>/dev/null | tr '\n' ' ' || true)"
userdel mimas-node 2>/dev/null || true

rec ""
rec "Installer log: \`$W/installer.log\`. The throw-away key in \`$W/keys\` can be deleted."
echo; cat "$R"
