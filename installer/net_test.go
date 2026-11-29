// Tests for transactional SSH/firewall changes with automatic rollback
// (A0-04, §6, MIM-NODE-005). The real installer script runs against a
// temporary root (MIMAS_ROOT); sshd, nft, systemctl, systemd-run and ss are
// replaced by stubs that record every call and keep a fake "live" state:
//
//	$ROOT/nft.table    the live nftables table inet mimas_node (absent = none)
//	$ROOT/timer.cmd    the armed rollback timer's command (absent = none)
//	$ROOT/calls.log    every stub call, in order
//
// No real SSH daemon or firewall is touched. What the stubs cannot show
// (Ubuntu's ssh.socket generator, real nft syntax, a real lockout) is covered
// by spikes/a0-04-installer/vps-net-test.sh on a test VPS.
package installer

import (
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

const (
	dropinRel = "etc/ssh/sshd_config.d/10-mimas-node.conf"
	fwFileRel = "etc/mimas-node/firewall.nft"
	netState  = "var/lib/mimas-node/net/state"
)

// Stubs. Behaviour switches come from STUB_* environment variables.
var stubs = map[string]string{
	"sshd": `#!/usr/bin/env bash
echo "sshd $*" >>"$MIMAS_ROOT/calls.log"
d="$MIMAS_ROOT/` + dropinRel + `"
case "$1" in
  -T)
    if [[ "${2:-}" == -f ]]; then # an explicit config: its Port lines and those of its Includes
      ports=$(awk '$1=="Port" {print $2}' "$3")
      for inc in $(awk '$1=="Include" {print $2}' "$3"); do
        for g in $inc; do [[ -f "$g" ]] && ports+=" $(awk '$1=="Port" {print $2}' "$g")"; done
      done
      [[ -n "${ports// /}" ]] || ports=22
      for p in $ports; do echo "port $p"; done
    elif [[ -f "$d" ]] && grep -q '^Port ' "$d"; then awk '$1=="Port" {print "port " $2}' "$d"
    else for p in ${STUB_SSHD_PORT:-22}; do echo "port $p"; done; fi ;;
  -t) [[ "${STUB_SSHD_T_FAIL:-}" == 1 ]] && { echo "sshd: bad configuration" >&2; exit 255; }; exit 0 ;;
esac
`,
	"nft": `#!/usr/bin/env bash
echo "nft $*" >>"$MIMAS_ROOT/calls.log"
t="$MIMAS_ROOT/nft.table"
case "$1 $2" in
  "-c -f") [[ "${STUB_NFT_CHECK_FAIL:-}" == 1 ]] && { echo "nft: syntax error" >&2; exit 1; }; exit 0 ;;
  "-f "*)
    [[ "${STUB_NFT_APPLY_FAIL:-}" == 1 ]] && { echo "nft: apply failed" >&2; exit 1; }
    # keep only what follows the last "delete table" line: the new table body
    awk '/^delete table inet mimas_node/ {buf=""; next} {buf = buf $0 "\n"} END {printf "%s", buf}' "$2" >"$t.new"
    mv "$t.new" "$t" ;;
  "list table") [[ -f "$t" ]] || exit 1; cat "$t" ;;
  "delete table") [[ -f "$t" ]] || exit 1; rm -f "$t" ;;
esac
`,
	"systemd-run": `#!/usr/bin/env bash
d="$MIMAS_ROOT/` + dropinRel + `"
echo "systemd-run $* [dropin:$([[ -f "$d" ]] && echo yes || echo no) table:$([[ -f "$MIMAS_ROOT/nft.table" ]] && echo yes || echo no)]" >>"$MIMAS_ROOT/calls.log"
[[ "${STUB_RUN_FAIL:-}" == 1 ]] && exit 1
cmd=()
for a in "$@"; do
  if [[ ${#cmd[@]} -gt 0 || "$a" != -* ]]; then cmd+=("$a"); fi
done
printf '%q ' "${cmd[@]}" >"$MIMAS_ROOT/timer.cmd"
`,
	"systemctl": `#!/usr/bin/env bash
echo "systemctl $*" >>"$MIMAS_ROOT/calls.log"
case "$*" in
  "is-active --quiet ssh.socket") [[ "${STUB_SOCKET:-1}" == 1 ]] ;;
  "stop mimas-net-rollback.timer") rm -f "$MIMAS_ROOT/timer.cmd" ;;
  "restart ssh.socket"|"reload ssh.service") [[ "${STUB_RELOAD_FAIL:-}" != 1 ]] ;;
  "daemon-reload") [[ "${STUB_DAEMON_RELOAD_FAIL:-}" != 1 ]] ;;
  "enable mimas-net-boot.service")
    d="$MIMAS_ROOT/` + dropinRel + `" u="$MIMAS_ROOT/etc/systemd/system/mimas-net-boot.service"
    echo "  [dropin:$([[ -f "$d" ]] && echo yes || echo no) unit:$([[ -f "$u" ]] && echo yes || echo no)]" >>"$MIMAS_ROOT/calls.log" ;;
  *) exit 0 ;;
esac
`,
	// ss -Hltn: sshd ports (from the drop-in, or STUB_SS_PORTS) plus
	// STUB_SS_EXTRA (other TCP services); ss -Hlun: STUB_SS_UDP.
	"ss": `#!/usr/bin/env bash
echo "ss $*" >>"$MIMAS_ROOT/calls.log"
d="$MIMAS_ROOT/` + dropinRel + `"
if [[ "$1" == *u* ]]; then
  for p in ${STUB_SS_UDP:-}; do echo "UNCONN 0 0 0.0.0.0:$p 0.0.0.0:*"; done
  exit 0
fi
ports=${STUB_SS_PORTS:-}
if [[ -z "$ports" ]]; then
  if [[ -f "$d" ]] && grep -q '^Port ' "$d"; then ports=$(awk '$1=="Port" {print $2}' "$d"); else ports=${STUB_SSHD_PORT:-22}; fi
fi
for p in $ports ${STUB_SS_EXTRA:-}; do echo "LISTEN 0 4096 0.0.0.0:$p 0.0.0.0:*"; done
echo "LISTEN 0 4096 127.0.0.53%lo:53 0.0.0.0:*"
echo "LISTEN 0 4096 [::1]:8080 [::]:*"
`,
}

type netEnv struct {
	root string
	bin  string
	env  []string
}

func newNetEnv(t *testing.T) *netEnv {
	t.Helper()
	n := &netEnv{root: t.TempDir(), bin: t.TempDir()}
	for name, body := range stubs {
		if err := os.WriteFile(filepath.Join(n.bin, name), []byte(body), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	os.MkdirAll(filepath.Join(n.root, "etc/ssh/sshd_config.d"), 0o755)
	return n
}

func (n *netEnv) run(t *testing.T, extraEnv []string, args ...string) result {
	t.Helper()
	script, _ := filepath.Abs("mimas-node-install.sh")
	return n.exec(t, extraEnv, append([]string{script}, args...)...)
}

func (n *netEnv) exec(t *testing.T, extraEnv []string, argv ...string) result {
	t.Helper()
	cmd := exec.Command("bash", argv...)
	cmd.Env = append(os.Environ(),
		"MIMAS_ROOT="+n.root,
		"PATH="+n.bin+string(os.PathListSeparator)+os.Getenv("PATH"),
		"MIMAS_NET_LISTEN_WAIT=1",
		"SSH_CONNECTION=", // set explicitly per test
	)
	cmd.Env = append(cmd.Env, n.env...)
	cmd.Env = append(cmd.Env, extraEnv...)
	out, err := cmd.CombinedOutput()
	code := 0
	if ee, ok := err.(*exec.ExitError); ok {
		code = ee.ExitCode()
	} else if err != nil {
		t.Fatal(err)
	}
	return result{code, string(out)}
}

// fireTimer runs the command the rollback timer was armed with, the way
// systemd would when nobody confirmed in time.
func (n *netEnv) fireTimer(t *testing.T, extraEnv ...string) result {
	t.Helper()
	b, err := os.ReadFile(filepath.Join(n.root, "timer.cmd"))
	if err != nil {
		t.Fatal("no rollback timer armed")
	}
	cmd := exec.Command("bash", "-c", "exec "+string(b))
	cmd.Env = append(os.Environ(), "MIMAS_ROOT="+n.root, "PATH="+n.bin+string(os.PathListSeparator)+os.Getenv("PATH"), "SSH_CONNECTION=")
	cmd.Env = append(cmd.Env, extraEnv...)
	out, err := cmd.CombinedOutput()
	code := 0
	if ee, ok := err.(*exec.ExitError); ok {
		code = ee.ExitCode()
	} else if err != nil {
		t.Fatal(err)
	}
	return result{code, string(out)}
}

func (n *netEnv) read(rel string) (string, bool) {
	b, err := os.ReadFile(filepath.Join(n.root, rel))
	return string(b), err == nil
}

func (n *netEnv) calls() string { s, _ := n.read("calls.log"); return s }

func (n *netEnv) status() string {
	s, _ := n.read(netState)
	for _, l := range strings.Split(s, "\n") {
		if v, ok := strings.CutPrefix(l, "status="); ok {
			return v
		}
	}
	return ""
}

func (n *netEnv) timerArmed() bool { _, ok := n.read("timer.cmd"); return ok }

// sshFrom pretends the command runs inside an SSH session that reached the
// server on the given port.
func sshFrom(port string) []string { return sshSession("50123", port) }

// sshSession is a distinct SSH connection: same client, other source port.
func sshSession(clientPort, serverPort string) []string {
	return []string{"SSH_CONNECTION=203.0.113.7 " + clientPort + " 198.51.100.1 " + serverPort}
}

func apply(t *testing.T, n *netEnv, extra []string, args ...string) result {
	t.Helper()
	return n.run(t, extra, append([]string{"net", "apply", "--rollback-after", "60"}, args...)...)
}

func ports(s string) []string {
	var p []string
	for _, l := range strings.Split(s, "\n") {
		f := strings.Fields(l)
		if len(f) == 2 && f[0] == "Port" {
			p = append(p, f[1])
		}
	}
	return p
}

func fwAllows(table, proto, port string) bool {
	return strings.Contains(table, proto+" dport "+port+" accept")
}

// --- the transaction -----------------------------------------------------

// The timer must exist before the first live change: if the session dies at
// any later point, the server still undoes the change by itself.
func TestNetApplyArmsRollbackBeforeAnyChange(t *testing.T) {
	n := newNetEnv(t)
	mustOK(t, apply(t, n, sshFrom("22"), "--ssh-port", "2222", "--allow", "tcp:443"))
	var runLine string
	for _, l := range strings.Split(n.calls(), "\n") {
		if strings.HasPrefix(l, "systemd-run") {
			runLine = l
		}
		if runLine == "" && (strings.HasPrefix(l, "nft -f") || strings.Contains(l, "restart ssh.socket") || strings.Contains(l, "reload ssh")) {
			t.Fatalf("live change before the rollback timer was armed: %q\n%s", l, n.calls())
		}
	}
	if !strings.Contains(runLine, "[dropin:no table:no]") {
		t.Fatalf("SSH or firewall already changed when the timer was armed: %q", runLine)
	}
	if !strings.Contains(runLine, "--on-active=60s") || !n.timerArmed() {
		t.Fatalf("timer not armed for 60s: %q", runLine)
	}
	if n.status() != "pending" {
		t.Fatalf("status %q, want pending", n.status())
	}
}

// While unconfirmed, the old SSH port stays open next to the new one, so the
// session that started the change is never the only way in.
func TestNetPendingKeepsOldAndNewSSHPort(t *testing.T) {
	n := newNetEnv(t)
	res := apply(t, n, sshFrom("22"), "--ssh-port", "2222", "--allow", "tcp:443", "--allow", "udp:443")
	mustOK(t, res)
	d, _ := n.read(dropinRel)
	if got := strings.Join(ports(d), ","); got != "22,2222" {
		t.Fatalf("pending sshd ports %q, want 22,2222\n%s", got, d)
	}
	tbl, _ := n.read("nft.table")
	for _, want := range [][2]string{{"tcp", "22"}, {"tcp", "2222"}, {"tcp", "443"}, {"udp", "443"}} {
		if !fwAllows(tbl, want[0], want[1]) {
			t.Errorf("firewall does not allow %s/%s while pending:\n%s", want[0], want[1], tbl)
		}
	}
	for _, must := range []string{"policy drop", "ct state established,related accept", `iif "lo" accept`, "ipv6-icmp"} {
		if !strings.Contains(tbl, must) {
			t.Errorf("firewall lacks %q:\n%s", must, tbl)
		}
	}
	if !strings.Contains(res.output, "net confirm") || !strings.Contains(res.output, "2222") {
		t.Fatalf("no instruction how to confirm from the new port:\n%s", res.output)
	}
}

// Confirming from a session on the new port proves the new login works; only
// then the old port is closed and the timer cancelled.
func TestNetConfirmFromNewPortCommits(t *testing.T) {
	n := newNetEnv(t)
	mustOK(t, apply(t, n, sshFrom("22"), "--ssh-port", "2222", "--allow", "tcp:443"))
	mustOK(t, n.run(t, sshFrom("2222"), "net", "confirm"))
	d, _ := n.read(dropinRel)
	if got := strings.Join(ports(d), ","); got != "2222" {
		t.Fatalf("committed sshd ports %q, want 2222", got)
	}
	tbl, _ := n.read("nft.table")
	if fwAllows(tbl, "tcp", "22") || !fwAllows(tbl, "tcp", "2222") || !fwAllows(tbl, "tcp", "443") {
		t.Fatalf("committed firewall wrong:\n%s", tbl)
	}
	if n.timerArmed() {
		t.Fatal("rollback timer still armed after confirm")
	}
	if n.status() != "committed" {
		t.Fatalf("status %q", n.status())
	}
	if fw, ok := n.read(fwFileRel); !ok || !fwAllows(fw, "tcp", "2222") {
		t.Fatal("committed firewall not saved for reboot")
	}
}

// A session on the OLD port proves nothing about the new one.
func TestNetConfirmRefusedFromOldPortOrWithoutSSH(t *testing.T) {
	n := newNetEnv(t)
	mustOK(t, apply(t, n, sshFrom("22"), "--ssh-port", "2222"))
	// a NEW session, but on the old port
	mustFail(t, n.run(t, sshSession("50200", "22"), "net", "confirm"), "came in on port 22")
	mustFail(t, n.run(t, nil, "net", "confirm"), "not in an SSH session")
	if n.status() != "pending" || !n.timerArmed() {
		t.Fatalf("refused confirm changed the transaction: status %q, timer %v", n.status(), n.timerArmed())
	}
	// From the console (no SSH at all) the operator may confirm deliberately.
	mustOK(t, n.run(t, nil, "net", "confirm", "--from-console"))
	if n.status() != "committed" {
		t.Fatalf("status %q", n.status())
	}
}

// Nobody confirmed: the timer restores exactly what was there before.
func TestNetTimeoutRestoresPreviousStateExactly(t *testing.T) {
	n := newNetEnv(t)
	oldDropin := "# admin's own settings\nPort 22\n"
	oldTable := "table inet mimas_node {\n\t# previous rules\n}\n"
	oldFw := "# previous saved firewall\n"
	os.WriteFile(filepath.Join(n.root, dropinRel), []byte(oldDropin), 0o644)
	os.WriteFile(filepath.Join(n.root, "nft.table"), []byte(oldTable), 0o644)
	os.MkdirAll(filepath.Join(n.root, "etc/mimas-node"), 0o700)
	os.WriteFile(filepath.Join(n.root, fwFileRel), []byte(oldFw), 0o600)

	mustOK(t, apply(t, n, sshFrom("22"), "--ssh-port", "2222", "--allow", "tcp:443"))
	before := len(n.calls())
	res := n.fireTimer(t)
	mustOK(t, res)
	if !strings.Contains(n.calls()[before:], "restart ssh.socket") {
		t.Fatal("ssh not restarted by the rollback, so sshd keeps listening on the new port")
	}
	if d, _ := n.read(dropinRel); d != oldDropin {
		t.Fatalf("sshd drop-in not restored:\n%q", d)
	}
	if tbl, _ := n.read("nft.table"); tbl != oldTable {
		t.Fatalf("firewall table not restored:\n%q", tbl)
	}
	if fw, _ := n.read(fwFileRel); fw != oldFw {
		t.Fatalf("saved firewall not restored:\n%q", fw)
	}
	if n.status() != "rolled-back" {
		t.Fatalf("status %q", n.status())
	}
}

// What did not exist before must not exist after the rollback.
func TestNetTimeoutRemovesWhatDidNotExist(t *testing.T) {
	n := newNetEnv(t)
	mustOK(t, apply(t, n, sshFrom("22"), "--ssh-port", "2222"))
	mustOK(t, n.fireTimer(t))
	for _, rel := range []string{dropinRel, "nft.table", fwFileRel, "etc/systemd/system/mimas-net-boot.service"} {
		if _, ok := n.read(rel); ok {
			t.Errorf("%s left after rollback", rel)
		}
	}
}

// A late timer after a confirm must not undo the confirmed change.
func TestNetRollbackAfterConfirmIsNoop(t *testing.T) {
	n := newNetEnv(t)
	mustOK(t, apply(t, n, sshFrom("22"), "--ssh-port", "2222"))
	cmd, _ := n.read("timer.cmd")
	mustOK(t, n.run(t, sshFrom("2222"), "net", "confirm"))
	os.WriteFile(filepath.Join(n.root, "timer.cmd"), []byte(cmd), 0o644)
	res := n.fireTimer(t)
	mustOK(t, res)
	if !strings.Contains(res.output, "nothing to roll back") {
		t.Fatalf("late rollback did not explain itself:\n%s", res.output)
	}
	if d, _ := n.read(dropinRel); strings.Join(ports(d), ",") != "2222" || n.status() != "committed" {
		t.Fatal("late rollback undid a confirmed change")
	}
}

// --- failures inside the transaction --------------------------------------

func TestNetInvalidFirewallRejectedBeforeAnyChange(t *testing.T) {
	n := newNetEnv(t)
	mustFail(t, apply(t, n, append(sshFrom("22"), "STUB_NFT_CHECK_FAIL=1"), "--ssh-port", "2222"), "firewall")
	if n.timerArmed() || strings.Contains(n.calls(), "systemd-run") {
		t.Fatal("timer armed although nothing could be applied")
	}
	if _, ok := n.read(dropinRel); ok {
		t.Fatal("sshd configuration changed after a failed firewall check")
	}
}

func TestNetInvalidSSHConfigRolledBackImmediately(t *testing.T) {
	n := newNetEnv(t)
	mustFail(t, apply(t, n, append(sshFrom("22"), "STUB_SSHD_T_FAIL=1"), "--ssh-port", "2222"), "rolled back")
	if _, ok := n.read(dropinRel); ok {
		t.Fatal("invalid sshd configuration left in place")
	}
	if _, ok := n.read("nft.table"); ok {
		t.Fatal("firewall applied although sshd configuration was invalid")
	}
	for _, l := range strings.Split(n.calls(), "\n") {
		if strings.HasPrefix(l, "nft -f") {
			t.Fatalf("firewall applied: %q", l)
		}
	}
	if n.timerArmed() || n.status() != "rolled-back" {
		t.Fatalf("after immediate rollback: timer %v, status %q", n.timerArmed(), n.status())
	}
}

func TestNetFirewallApplyFailureRolledBack(t *testing.T) {
	n := newNetEnv(t)
	mustFail(t, apply(t, n, append(sshFrom("22"), "STUB_NFT_APPLY_FAIL=1"), "--ssh-port", "2222"), "rolled back")
	if _, ok := n.read(dropinRel); ok || n.status() != "rolled-back" {
		t.Fatalf("sshd change kept after firewall failure: status %q", n.status())
	}
}

// sshd accepted the configuration but does not listen on the new port.
func TestNetNotListeningOnNewPortRolledBack(t *testing.T) {
	n := newNetEnv(t)
	mustFail(t, apply(t, n, append(sshFrom("22"), "STUB_SS_PORTS=22"), "--ssh-port", "2222"), "not listening")
	if _, ok := n.read(dropinRel); ok || n.status() != "rolled-back" {
		t.Fatalf("change kept although sshd does not listen: status %q", n.status())
	}
}

func TestNetTimerFailureChangesNothing(t *testing.T) {
	n := newNetEnv(t)
	mustFail(t, apply(t, n, append(sshFrom("22"), "STUB_RUN_FAIL=1"), "--ssh-port", "2222"), "timer")
	if _, ok := n.read(dropinRel); ok {
		t.Fatal("sshd changed without a rollback timer")
	}
	if n.status() == "pending" {
		t.Fatal("status left pending without a timer")
	}
}

func TestNetSecondApplyRefusedWhilePending(t *testing.T) {
	n := newNetEnv(t)
	mustOK(t, apply(t, n, sshFrom("22"), "--ssh-port", "2222"))
	before, _ := n.read(dropinRel)
	mustFail(t, apply(t, n, sshFrom("22"), "--ssh-port", "2200"), "pending")
	if after, _ := n.read(dropinRel); after != before {
		t.Fatal("second apply changed a pending transaction")
	}
}

// --- details ---------------------------------------------------------------

// Ubuntu 24.04 runs sshd through ssh.socket: the port lives in the socket
// unit, so a plain "reload ssh" would keep listening on the old port.
func TestNetSocketActivatedSSHRestartsSocket(t *testing.T) {
	n := newNetEnv(t)
	mustOK(t, apply(t, n, sshFrom("22"), "--ssh-port", "2222"))
	c := n.calls()
	if !strings.Contains(c, "systemctl daemon-reload") || !strings.Contains(c, "systemctl restart ssh.socket") {
		t.Fatalf("ssh.socket not regenerated and restarted:\n%s", c)
	}
	n2 := newNetEnv(t)
	mustOK(t, apply(t, n2, append(sshFrom("22"), "STUB_SOCKET=0"), "--ssh-port", "2222"))
	if c := n2.calls(); !strings.Contains(c, "systemctl reload ssh.service") || strings.Contains(c, "restart ssh.socket") {
		t.Fatalf("classic sshd must be reloaded, not socket-restarted:\n%s", c)
	}
}

func TestNetSamePortNoPasswordLogin(t *testing.T) {
	n := newNetEnv(t)
	mustOK(t, apply(t, n, sshFrom("22"), "--no-password-login"))
	d, _ := n.read(dropinRel)
	if strings.Join(ports(d), ",") != "22" || !strings.Contains(d, "PasswordAuthentication no") || !strings.Contains(d, "KbdInteractiveAuthentication no") {
		t.Fatalf("drop-in:\n%s", d)
	}
	// The session that applied the change proves nothing: it was already
	// logged in. Only a NEW connection shows that login still works.
	mustFail(t, n.run(t, sshFrom("22"), "net", "confirm"), "NEW")
	mustOK(t, n.run(t, sshSession("50999", "22"), "net", "confirm"))
	if n.status() != "committed" {
		t.Fatalf("status %q", n.status())
	}
}

func TestNetArgumentsValidatedBeforeAnything(t *testing.T) {
	for _, args := range [][]string{
		{"--ssh-port", "0"}, {"--ssh-port", "65536"}, {"--ssh-port", "22x"}, {"--ssh-port", "022"},
		{"--allow", "icmp:1"}, {"--allow", "tcp:"}, {"--allow", "tcp:70000"},
		{"--rollback-after", "5"}, {"--rollback-after", "3600"}, {"--bogus"},
	} {
		n := newNetEnv(t)
		res := n.run(t, sshFrom("22"), append([]string{"net", "apply"}, args...)...)
		if res.code == 0 {
			t.Errorf("%v accepted", args)
		}
		if n.calls() != "" {
			t.Errorf("%v: commands ran before validation:\n%s", args, n.calls())
		}
	}
}

// A reboot loses the transient timer; the boot unit finishes its job.
func TestNetBootRollsBackPendingAndRestoresCommitted(t *testing.T) {
	n := newNetEnv(t)
	mustOK(t, apply(t, n, sshFrom("22"), "--ssh-port", "2222"))
	if _, ok := n.read("etc/systemd/system/mimas-net-boot.service"); !ok {
		t.Fatal("boot unit not installed while pending")
	}
	os.Remove(filepath.Join(n.root, "timer.cmd")) // reboot: transient timer gone
	os.Remove(filepath.Join(n.root, "nft.table")) // reboot: nft rules gone
	mustOK(t, n.run(t, nil, "net", "boot"))
	if _, ok := n.read(dropinRel); ok || n.status() != "rolled-back" {
		t.Fatalf("pending change survived a reboot: status %q", n.status())
	}

	n2 := newNetEnv(t)
	mustOK(t, apply(t, n2, sshFrom("22"), "--ssh-port", "2222"))
	mustOK(t, n2.run(t, sshFrom("2222"), "net", "confirm"))
	os.Remove(filepath.Join(n2.root, "nft.table"))
	mustOK(t, n2.run(t, nil, "net", "boot"))
	if tbl, _ := n2.read("nft.table"); !fwAllows(tbl, "tcp", "2222") {
		t.Fatalf("committed firewall not restored at boot:\n%s", tbl)
	}
}

// A rolled-back second change returns to the first confirmed one, and that
// firewall must still come back after a reboot.
func TestNetBootAfterRollbackLoadsPreviouslyConfirmedFirewall(t *testing.T) {
	n := newNetEnv(t)
	mustOK(t, apply(t, n, sshFrom("22"), "--ssh-port", "2222"))
	mustOK(t, n.run(t, sshFrom("2222"), "net", "confirm"))
	mustOK(t, apply(t, n, sshSession("50300", "2222"), "--ssh-port", "2200"))
	mustOK(t, n.fireTimer(t))
	if n.status() != "rolled-back" {
		t.Fatalf("status %q", n.status())
	}
	os.Remove(filepath.Join(n.root, "nft.table")) // reboot
	mustOK(t, n.run(t, nil, "net", "boot"))
	tbl, _ := n.read("nft.table")
	if !fwAllows(tbl, "tcp", "2222") || fwAllows(tbl, "tcp", "2200") {
		t.Fatalf("after reboot the first confirmed firewall must be active:\n%s", tbl)
	}
	if d, _ := n.read(dropinRel); strings.Join(ports(d), ",") != "2222" {
		t.Fatalf("sshd drop-in after rollback: %q", d)
	}
}

// --- review fixes ------------------------------------------------------------

// Review #1: at boot the rollback runs inside mimas-net-boot.service, ordered
// before ssh.socket. A blocking "systemctl restart ssh.socket" there would
// wait for a job that waits for this very unit: boot deadlock. At boot only
// daemon-reload (regenerates ssh.socket from the restored config) is allowed.
func TestNetBootRollbackDoesNotRestartSSH(t *testing.T) {
	n := newNetEnv(t)
	mustOK(t, apply(t, n, sshFrom("22"), "--ssh-port", "2222"))
	unit, _ := n.read("etc/systemd/system/mimas-net-boot.service")
	if !strings.Contains(unit, "Before=network-pre.target ssh.socket ssh.service") {
		t.Fatalf("boot unit must run before ssh.socket:\n%s", unit)
	}
	before := len(n.calls())
	mustOK(t, n.run(t, nil, "net", "boot"))
	c := n.calls()[before:]
	if strings.Contains(c, "restart ssh.socket") || strings.Contains(c, "reload ssh.service") || strings.Contains(c, "systemctl is-active") {
		t.Fatalf("boot rollback touched the ssh units (deadlock risk):\n%s", c)
	}
	if !strings.Contains(c, "systemctl daemon-reload") {
		t.Fatalf("boot rollback must regenerate ssh.socket via daemon-reload:\n%s", c)
	}
	// Found on the real VPS: early in boot /run/sshd is missing and "sshd -t"
	// fails on any configuration.
	if !exists(n.root, "run/sshd") {
		t.Fatal("boot rollback did not create /run/sshd before sshd -t")
	}
	if n.status() != "rolled-back" {
		t.Fatalf("status %q", n.status())
	}
}

// Review #2: uninstall must not delete what the boot hook and the rollback
// timer execute, and must not run while a change is pending.
func TestNetUninstallKeepsNetworkState(t *testing.T) {
	r, n := newRelease(t), newNetEnv(t)
	mustOK(t, install(t, r, n.root, r.publish(t, "0.1.0")))
	mustOK(t, apply(t, n, sshFrom("22"), "--ssh-port", "2222"))
	mustFail(t, n.run(t, nil, "uninstall", "--yes"), "pending")
	if !exists(n.root, "opt/mimas-node/current") {
		t.Fatal("uninstall proceeded while a network change was pending")
	}
	mustOK(t, n.run(t, sshFrom("2222"), "net", "confirm"))
	mustOK(t, n.run(t, nil, "uninstall", "--yes", "--purge"))
	for _, rel := range []string{"var/lib/mimas-node/net/mimas-node-install.sh", netState, fwFileRel} {
		if !exists(n.root, rel) {
			t.Errorf("%s removed by uninstall: the boot hook would lose the committed firewall", rel)
		}
	}
	if exists(n.root, "opt/mimas-node") || exists(n.root, "var/lib/mimas-node/installed") {
		t.Fatal("program files left after uninstall")
	}
}

// Review #3: without --ssh-port every current sshd port is kept.
func TestNetWithoutSSHPortKeepsAllCurrentPorts(t *testing.T) {
	n := newNetEnv(t)
	n.env = []string{"STUB_SSHD_PORT=22 2200"}
	mustOK(t, apply(t, n, sshFrom("22"), "--allow", "tcp:443"))
	mustOK(t, n.run(t, sshSession("50400", "2200"), "net", "confirm"))
	d, _ := n.read(dropinRel)
	if got := strings.Join(ports(d), ","); got != "22,2200" {
		t.Fatalf("final sshd ports %q, want 22,2200", got)
	}
	tbl, _ := n.read("nft.table")
	if !fwAllows(tbl, "tcp", "22") || !fwAllows(tbl, "tcp", "2200") || !fwAllows(tbl, "tcp", "443") {
		t.Fatalf("final firewall:\n%s", tbl)
	}
}

// Review #4: a new SSH port already used by another service is refused
// before anything changes (the listening check could not tell them apart).
func TestNetNewPortInUseRefusedBeforeAnyChange(t *testing.T) {
	n := newNetEnv(t)
	mustFail(t, apply(t, n, append(sshFrom("22"), "STUB_SS_EXTRA=8443"), "--ssh-port", "8443"), "already in use")
	if strings.Contains(n.calls(), "systemd-run") {
		t.Fatal("timer armed although the port is taken")
	}
	if _, ok := n.read(dropinRel); ok {
		t.Fatal("sshd changed although the port is taken")
	}
}

// Review #5: services listening on public addresses that the new firewall
// will block are named before the change is confirmed.
func TestNetWarnsAboutBlockedListeningServices(t *testing.T) {
	n := newNetEnv(t)
	res := apply(t, n, append(sshFrom("22"), "STUB_SS_EXTRA=443", "STUB_SS_UDP=443 51820"), "--ssh-port", "2222", "--allow", "udp:443")
	mustOK(t, res)
	if !strings.Contains(res.output, "tcp/443") || !strings.Contains(res.output, "udp/51820") {
		t.Fatalf("no warning about blocked listening services:\n%s", res.output)
	}
	for _, quiet := range []string{"udp/443", "tcp/22 ", "tcp/53", "tcp/8080"} {
		if strings.Contains(res.output, quiet) {
			t.Errorf("warned about allowed or loopback port %q:\n%s", quiet, res.output)
		}
	}
}

// Review #6: after an incomplete immediate rollback the transaction is being
// undone; confirm must not commit it, while the timer still finishes the undo.
func TestNetIncompleteRollbackCannotBeConfirmed(t *testing.T) {
	n := newNetEnv(t)
	mustFail(t, apply(t, n, append(sshFrom("22"), "STUB_RELOAD_FAIL=1"), "--ssh-port", "2222"), "INCOMPLETE")
	if n.status() != "rollback-incomplete" || !n.timerArmed() {
		t.Fatalf("status %q, timer %v", n.status(), n.timerArmed())
	}
	mustFail(t, n.run(t, sshFrom("2222"), "net", "confirm"), "no pending")
	mustFail(t, apply(t, n, sshFrom("22"), "--ssh-port", "2200"), "pending")
	mustOK(t, n.fireTimer(t))
	if n.status() != "rolled-back" {
		t.Fatalf("timer did not finish the rollback: status %q", n.status())
	}
	if _, ok := n.read(dropinRel); ok {
		t.Fatal("drop-in left after the retried rollback")
	}
}

// --- second review (PR #8) --------------------------------------------------

// The boot hook must be installed and enabled BEFORE the first live change:
// a reboot right after the drop-in is written would otherwise leave a pending
// change with neither a timer (lost on reboot) nor a boot hook to undo it.
func TestNetBootHookInstalledBeforeFirstLiveChange(t *testing.T) {
	n := newNetEnv(t)
	mustOK(t, apply(t, n, sshFrom("22"), "--ssh-port", "2222"))
	c := n.calls()
	if !strings.Contains(c, "enable mimas-net-boot.service\n  [dropin:no unit:yes]") {
		t.Fatalf("boot hook enabled after the sshd drop-in was written (or not at all):\n%s", c)
	}
	if strings.Index(c, "enable mimas-net-boot.service") > strings.Index(c, "nft -f") {
		t.Fatalf("boot hook enabled after the firewall change:\n%s", c)
	}
}

// If the rollback run by the timer fails, systemd itself must retry it: the
// transient service is created with Restart=on-failure and no start limit,
// and the failed run exits non-zero so that the restart happens.
func TestNetTimerRollbackFailureIsRetried(t *testing.T) {
	n := newNetEnv(t)
	mustOK(t, apply(t, n, sshFrom("22"), "--ssh-port", "2222"))
	var run string
	for _, l := range strings.Split(n.calls(), "\n") {
		if strings.HasPrefix(l, "systemd-run") {
			run = l
		}
	}
	for _, p := range []string{"--property=Restart=on-failure", "--property=RestartSec=", "--property=StartLimitIntervalSec=0"} {
		if !strings.Contains(run, p) {
			t.Errorf("rollback service lacks %s: %q", p, run)
		}
	}
	res := n.fireTimer(t, "STUB_RELOAD_FAIL=1")
	if res.code == 0 {
		t.Fatalf("failed rollback exited 0, systemd would not retry it:\n%s", res.output)
	}
	if n.status() != "rollback-incomplete" || !n.timerArmed() {
		t.Fatalf("after a failed timer rollback: status %q, timer %v", n.status(), n.timerArmed())
	}
	mustOK(t, n.fireTimer(t)) // systemd's restart, now succeeding
	if n.status() != "rolled-back" {
		t.Fatalf("retry did not finish the rollback: %q", n.status())
	}
}

// A rollback at boot that fails arms a retry timer (it cannot wait at boot).
func TestNetBootRollbackFailureArmsRetry(t *testing.T) {
	n := newNetEnv(t)
	mustOK(t, apply(t, n, sshFrom("22"), "--ssh-port", "2222"))
	os.Remove(filepath.Join(n.root, "timer.cmd")) // reboot: transient timer gone
	os.Remove(filepath.Join(n.root, "nft.table"))
	res := n.run(t, []string{"STUB_DAEMON_RELOAD_FAIL=1"}, "net", "boot")
	if res.code == 0 {
		t.Fatalf("incomplete boot rollback reported success:\n%s", res.output)
	}
	if n.status() != "rollback-incomplete" || !n.timerArmed() {
		t.Fatalf("after a failed boot rollback: status %q, retry timer %v", n.status(), n.timerArmed())
	}
	// at boot a blocking systemd-run would wait for sysinit.target, which
	// waits for the boot unit itself
	lines := strings.Split(strings.TrimSpace(n.calls()), "\n")
	var bootRun string
	for _, l := range lines {
		if strings.HasPrefix(l, "systemd-run") {
			bootRun = l // the last one is the retry armed at boot
		}
	}
	if !strings.Contains(bootRun, "--no-block") {
		t.Fatalf("retry timer armed at boot without --no-block: %q", bootRun)
	}
	mustOK(t, n.fireTimer(t))
	if n.status() != "rolled-back" {
		t.Fatalf("retry after boot did not finish the rollback: %q", n.status())
	}
	if _, ok := n.read(dropinRel); ok {
		t.Fatal("drop-in left after the retried rollback")
	}
}

// --- net remove ---------------------------------------------------------------

// mainConfig writes an Ubuntu-like /etc/ssh/sshd_config (Include first).
func mainConfig(n *netEnv, extra string) {
	os.WriteFile(filepath.Join(n.root, "etc/ssh/sshd_config"),
		[]byte("Include /etc/ssh/sshd_config.d/*.conf\n"+extra+"KbdInteractiveAuthentication no\n"), 0o644)
}

// managed applies and confirms "SSH on 2222, tcp/443 open".
func managed(t *testing.T, n *netEnv) {
	t.Helper()
	mainConfig(n, "")
	mustOK(t, apply(t, n, sshFrom("22"), "--ssh-port", "2222", "--allow", "tcp:443", "--no-password-login"))
	mustOK(t, n.run(t, sshFrom("2222"), "net", "confirm"))
}

func remove(t *testing.T, n *netEnv, extra []string) result {
	t.Helper()
	return n.run(t, extra, "net", "remove", "--rollback-after", "60")
}

// remove is a transaction too: until confirmed, the managed port and the
// base port (what sshd uses without Mimas) are both open; the firewall table
// goes away (that only opens ports). Confirm only from a NEW session on the
// base port; then nothing of Mimas' network management is left.
func TestNetRemoveReturnsToBaseSSHAndNoFirewall(t *testing.T) {
	n := newNetEnv(t)
	managed(t, n)
	mustOK(t, remove(t, n, sshSession("50500", "2222")))
	d, _ := n.read(dropinRel)
	if got := strings.Join(ports(d), ","); got != "22,2222" {
		t.Fatalf("pending remove: sshd ports %q, want 22,2222", got)
	}
	if strings.Contains(d, "PasswordAuthentication") {
		t.Fatalf("pending remove keeps Mimas' auth settings:\n%s", d)
	}
	if _, ok := n.read("nft.table"); ok {
		t.Fatal("pending remove kept the firewall table")
	}
	if n.status() != "pending" || !n.timerArmed() {
		t.Fatalf("status %q timer %v", n.status(), n.timerArmed())
	}
	mustFail(t, n.run(t, sshSession("50600", "2222"), "net", "confirm"), "came in on port 2222")
	mustOK(t, n.run(t, sshSession("50700", "22"), "net", "confirm"))
	for _, rel := range []string{dropinRel, "nft.table", fwFileRel, "etc/systemd/system/mimas-net-boot.service"} {
		if _, ok := n.read(rel); ok {
			t.Errorf("%s left after net remove", rel)
		}
	}
	if n.status() != "removed" || n.timerArmed() {
		t.Fatalf("after remove: status %q timer %v", n.status(), n.timerArmed())
	}
	// a later apply works again from scratch
	mustOK(t, apply(t, n, sshSession("50800", "22"), "--ssh-port", "2200"))
}

// The base port is what the rest of the sshd configuration says.
func TestNetRemoveUsesPortFromMainConfig(t *testing.T) {
	n := newNetEnv(t)
	mainConfig(n, "Port 2022\n")
	n.env = []string{"STUB_SSHD_PORT=2022"}
	mustOK(t, apply(t, n, sshFrom("2022"), "--ssh-port", "2222"))
	mustOK(t, n.run(t, sshFrom("2222"), "net", "confirm"))
	mustOK(t, remove(t, n, sshSession("50500", "2222")))
	d, _ := n.read(dropinRel)
	if got := strings.Join(ports(d), ","); got != "2022,2222" {
		t.Fatalf("pending remove: sshd ports %q, want 2022,2222", got)
	}
}

func TestNetRemoveTimeoutRestoresManagedState(t *testing.T) {
	n := newNetEnv(t)
	managed(t, n)
	dBefore, _ := n.read(dropinRel)
	tBefore, _ := n.read("nft.table")
	mustOK(t, remove(t, n, sshSession("50500", "2222")))
	mustOK(t, n.fireTimer(t))
	if d, _ := n.read(dropinRel); d != dBefore {
		t.Fatalf("drop-in not restored:\n%s", d)
	}
	if tbl, _ := n.read("nft.table"); tbl != tBefore {
		t.Fatalf("firewall not restored:\n%s", tbl)
	}
	if _, ok := n.read(fwFileRel); !ok {
		t.Fatal("saved firewall not restored")
	}
	if _, ok := n.read("etc/systemd/system/mimas-net-boot.service"); !ok {
		t.Fatal("boot hook not restored")
	}
	if n.status() != "rolled-back" {
		t.Fatalf("status %q", n.status())
	}
}

func TestNetRemoveRefusedWhenNothingManagedOrPending(t *testing.T) {
	n := newNetEnv(t)
	mainConfig(n, "")
	mustFail(t, remove(t, n, sshFrom("22")), "nothing to remove")
	if strings.Contains(n.calls(), "systemd-run") {
		t.Fatal("timer armed with nothing to remove")
	}
	mustOK(t, apply(t, n, sshFrom("22"), "--ssh-port", "2222"))
	mustFail(t, remove(t, n, sshFrom("22")), "pending")
}

func TestNetManualRollbackAndStatus(t *testing.T) {
	n := newNetEnv(t)
	mustOK(t, apply(t, n, sshFrom("22"), "--ssh-port", "2222"))
	st := n.run(t, nil, "net", "status")
	mustOK(t, st)
	if !strings.Contains(st.output, "pending") {
		t.Fatalf("status output:\n%s", st.output)
	}
	mustOK(t, n.run(t, nil, "net", "rollback"))
	if n.timerArmed() || n.status() != "rolled-back" {
		t.Fatalf("manual rollback: timer %v status %q", n.timerArmed(), n.status())
	}
	if _, ok := n.read(dropinRel); ok {
		t.Fatal("drop-in left after manual rollback")
	}
}
