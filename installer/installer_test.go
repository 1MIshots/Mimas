// Tests for the Mimas Node installer (A0-04). They run the real shell script
// against a temporary root (MIMAS_ROOT) with real Ed25519 signatures verified
// by openssl. No system files are touched.
package installer

import (
	"crypto/ed25519"
	"crypto/rand"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/hex"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

type release struct {
	dir     string // "server" directory served via file://
	pub     string // base64 SPKI DER of the trusted key
	priv    ed25519.PrivateKey
	payload map[string][]byte // version → binary
}

func newRelease(t *testing.T) *release {
	t.Helper()
	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	der, _ := x509.MarshalPKIXPublicKey(pub)
	return &release{dir: t.TempDir(), pub: base64.StdEncoding.EncodeToString(der), priv: priv, payload: map[string][]byte{}}
}

func hostArch(t *testing.T) string {
	out, err := exec.Command("uname", "-m").Output()
	if err != nil {
		t.Fatal(err)
	}
	switch strings.TrimSpace(string(out)) {
	case "x86_64":
		return "linux-amd64"
	case "aarch64":
		return "linux-arm64"
	}
	t.Skip("unsupported test host architecture")
	return ""
}

// publish writes artifact, manifest and signature for a version and returns
// the manifest URL.
func (r *release) publish(t *testing.T, version string) string {
	t.Helper()
	bin := []byte(fmt.Sprintf("#!/bin/sh\necho mimas-node %s\n", version))
	r.payload[version] = bin
	name := "mimas-node-" + version
	if err := os.WriteFile(filepath.Join(r.dir, name), bin, 0o644); err != nil {
		t.Fatal(err)
	}
	sum := sha256.Sum256(bin)
	manifest := fmt.Sprintf("mimas-manifest v1\nproduct mimas-node\nversion %s\nchannel stable\nartifact %s %s %s\n",
		version, hostArch(t), hex.EncodeToString(sum[:]), name)
	mpath := filepath.Join(r.dir, "manifest-"+version)
	if err := os.WriteFile(mpath, []byte(manifest), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(mpath+".sig", ed25519.Sign(r.priv, []byte(manifest)), 0o644); err != nil {
		t.Fatal(err)
	}
	return "file://" + mpath
}

type result struct {
	code   int
	output string
}

func run(t *testing.T, root string, args ...string) result {
	t.Helper()
	script, _ := filepath.Abs("mimas-node-install.sh")
	cmd := exec.Command("bash", append([]string{script}, args...)...)
	cmd.Env = append(os.Environ(), "MIMAS_ROOT="+root)
	out, err := cmd.CombinedOutput()
	code := 0
	if ee, ok := err.(*exec.ExitError); ok {
		code = ee.ExitCode()
	} else if err != nil {
		t.Fatal(err)
	}
	return result{code, string(out)}
}

func install(t *testing.T, r *release, root, manifestURL string, extra ...string) result {
	t.Helper()
	return run(t, root, append([]string{"install", "--manifest", manifestURL, "--trusted-key", r.pub}, extra...)...)
}

func current(t *testing.T, root string) string {
	t.Helper()
	b, err := os.ReadFile(filepath.Join(root, "opt/mimas-node/current/mimas-node"))
	if err != nil {
		return ""
	}
	return string(b)
}

func mustOK(t *testing.T, res result) {
	t.Helper()
	if res.code != 0 {
		t.Fatalf("installer failed (%d):\n%s", res.code, res.output)
	}
}

func mustFail(t *testing.T, res result, wantInOutput string) {
	t.Helper()
	if res.code == 0 {
		t.Fatalf("installer succeeded but must fail:\n%s", res.output)
	}
	if !strings.Contains(res.output, wantInOutput) {
		t.Fatalf("output lacks %q:\n%s", wantInOutput, res.output)
	}
}

func exists(root, rel string) bool {
	_, err := os.Lstat(filepath.Join(root, rel))
	return err == nil
}

// --- tests ---

func TestFreshInstall(t *testing.T) {
	r, root := newRelease(t), t.TempDir()
	mustOK(t, install(t, r, root, r.publish(t, "0.1.0")))
	if got := current(t, root); got != string(r.payload["0.1.0"]) {
		t.Fatalf("installed binary: %q", got)
	}
	for _, p := range []string{"etc/systemd/system/mimas-node.service", "var/lib/mimas-node/installed"} {
		if !exists(root, p) {
			t.Errorf("missing %s", p)
		}
	}
	st, _ := os.Stat(filepath.Join(root, "opt/mimas-node/current/mimas-node"))
	if st.Mode().Perm() != 0o755 {
		t.Errorf("binary mode %v", st.Mode().Perm())
	}
}

// MIM-SEC-003: a modified manifest is rejected before anything is installed.
func TestTamperedManifestRejectedBeforeAnyChange(t *testing.T) {
	r, root := newRelease(t), t.TempDir()
	u := r.publish(t, "0.1.0")
	mpath := strings.TrimPrefix(u, "file://")
	b, _ := os.ReadFile(mpath)
	os.WriteFile(mpath, []byte(strings.Replace(string(b), "channel stable", "channel beta", 1)), 0o644)
	mustFail(t, install(t, r, root, u), "signature")
	if exists(root, "opt/mimas-node") || exists(root, "etc/systemd") {
		t.Fatal("installer changed the system after a failed signature check")
	}
}

func TestWrongTrustedKeyRejected(t *testing.T) {
	r, other, root := newRelease(t), newRelease(t), t.TempDir()
	mustFail(t, run(t, root, "install", "--manifest", r.publish(t, "0.1.0"), "--trusted-key", other.pub), "signature")
}

func TestMissingSignatureRejected(t *testing.T) {
	r, root := newRelease(t), t.TempDir()
	u := r.publish(t, "0.1.0")
	os.Remove(strings.TrimPrefix(u, "file://") + ".sig")
	mustFail(t, install(t, r, root, u), "signature")
}

func TestReplacedArtifactRejectedAndCurrentKept(t *testing.T) {
	r, root := newRelease(t), t.TempDir()
	mustOK(t, install(t, r, root, r.publish(t, "0.1.0")))
	u := r.publish(t, "0.2.0")
	os.WriteFile(filepath.Join(r.dir, "mimas-node-0.2.0"), []byte("#!/bin/sh\necho evil\n"), 0o644)
	mustFail(t, install(t, r, root, u), "SHA-256")
	if got := current(t, root); got != string(r.payload["0.1.0"]) {
		t.Fatalf("working version replaced after a failed upgrade: %q", got)
	}
}

func TestRerunIsIdempotent(t *testing.T) {
	r, root := newRelease(t), t.TempDir()
	u := r.publish(t, "0.1.0")
	mustOK(t, install(t, r, root, u))
	bin := filepath.Join(root, "opt/mimas-node/releases/0.1.0/mimas-node")
	before, _ := os.Stat(bin)
	res := install(t, r, root, u)
	mustOK(t, res)
	if !strings.Contains(res.output, "already installed") {
		t.Fatalf("second run did not detect the installed version:\n%s", res.output)
	}
	after, _ := os.Stat(bin)
	if !after.ModTime().Equal(before.ModTime()) {
		t.Fatal("second run rewrote the binary")
	}
}

func TestUpgradeKeepsPreviousAndRollbackWorks(t *testing.T) {
	r, root := newRelease(t), t.TempDir()
	mustOK(t, install(t, r, root, r.publish(t, "0.1.0")))
	mustOK(t, install(t, r, root, r.publish(t, "0.2.0")))
	if got := current(t, root); got != string(r.payload["0.2.0"]) {
		t.Fatalf("upgrade: %q", got)
	}
	mustOK(t, run(t, root, "rollback"))
	if got := current(t, root); got != string(r.payload["0.1.0"]) {
		t.Fatalf("rollback: %q", got)
	}
}

// A validly signed but older manifest (replay) must not downgrade the node.
func TestDowngradeRefused(t *testing.T) {
	r, root := newRelease(t), t.TempDir()
	old := r.publish(t, "0.1.0")
	mustOK(t, install(t, r, root, r.publish(t, "0.10.0")))
	mustFail(t, install(t, r, root, old), "downgrade")
	if got := current(t, root); got != string(r.payload["0.10.0"]) {
		t.Fatalf("downgraded to %q", got)
	}
}

// Re-running on a working node must not replace its identity (§6, MIM-NODE-005).
func TestReinstallKeepsNodeIdentity(t *testing.T) {
	r, root := newRelease(t), t.TempDir()
	mustOK(t, install(t, r, root, r.publish(t, "0.1.0"), "--token", "first-token-AAAA"))
	tok := filepath.Join(root, "etc/mimas-node/enroll.token")
	st, err := os.Stat(tok)
	if err != nil || st.Mode().Perm() != 0o600 {
		t.Fatalf("token file: %v %v", err, st)
	}
	os.MkdirAll(filepath.Join(root, "etc/mimas-node/identity"), 0o700)
	os.WriteFile(filepath.Join(root, "etc/mimas-node/identity/node.crt"), []byte("enrolled"), 0o600)
	os.Remove(tok) // the agent consumed the token after enrolling
	res := install(t, r, root, r.publish(t, "0.2.0"), "--token", "second-token-BBBB")
	mustOK(t, res)
	if exists(root, "etc/mimas-node/enroll.token") {
		t.Fatal("new token written although the node is already enrolled")
	}
	if !strings.Contains(res.output, "already enrolled") {
		t.Fatalf("installer did not say why the token was ignored:\n%s", res.output)
	}
	if b, _ := os.ReadFile(filepath.Join(root, "etc/mimas-node/identity/node.crt")); string(b) != "enrolled" {
		t.Fatal("identity overwritten")
	}
}

func TestTokenNeverPrinted(t *testing.T) {
	r, root := newRelease(t), t.TempDir()
	res := install(t, r, root, r.publish(t, "0.1.0"), "--token", "secret-token-XYZ-123")
	mustOK(t, res)
	if strings.Contains(res.output, "secret-token-XYZ-123") {
		t.Fatal("enrollment token printed to the console")
	}
}

func TestPlainHTTPRefused(t *testing.T) {
	r, root := newRelease(t), t.TempDir()
	mustFail(t, install(t, r, root, "http://example.invalid/manifest"), "https")
}

func TestUnsupportedOSRefused(t *testing.T) {
	r, root := newRelease(t), t.TempDir()
	osr := filepath.Join(t.TempDir(), "os-release")
	os.WriteFile(osr, []byte("ID=debian\nVERSION_ID=\"12\"\n"), 0o644)
	cmd := exec.Command("bash", "mimas-node-install.sh", "install", "--manifest", r.publish(t, "0.1.0"), "--trusted-key", r.pub)
	cmd.Env = append(os.Environ(), "MIMAS_ROOT="+root, "MIMAS_OS_RELEASE="+osr)
	out, err := cmd.CombinedOutput()
	if err == nil || !strings.Contains(string(out), "not supported") {
		t.Fatalf("unsupported OS accepted: %v\n%s", err, out)
	}
}

func TestUninstallNeedsConfirmationAndKeepsIdentity(t *testing.T) {
	r, root := newRelease(t), t.TempDir()
	mustOK(t, install(t, r, root, r.publish(t, "0.1.0")))
	os.MkdirAll(filepath.Join(root, "etc/mimas-node/identity"), 0o700)
	res := run(t, root, "uninstall")
	if res.code == 0 || !exists(root, "opt/mimas-node/current") || !strings.Contains(res.output, "--yes") {
		t.Fatalf("uninstall without --yes must only show the plan:\n%s", res.output)
	}
	mustOK(t, run(t, root, "uninstall", "--yes"))
	if exists(root, "opt/mimas-node") || exists(root, "etc/systemd/system/mimas-node.service") {
		t.Fatal("program files left after uninstall")
	}
	if !exists(root, "etc/mimas-node/identity") {
		t.Fatal("identity removed without --purge")
	}
}

// Found on the test VPS: StateDirectory=mimas-node made systemd chown the whole
// /var/lib/mimas-node — including the net/ copy of this script that root runs
// from the boot unit and the rollback timer — to the agent user, and the
// installer chowned /etc/mimas-node (with root's firewall.nft) to the agent.
// The agent may own only its own state and its identity.
func TestAgentOwnsOnlyItsOwnDirectories(t *testing.T) {
	r, root := newRelease(t), t.TempDir()
	mustOK(t, install(t, r, root, r.publish(t, "0.1.0"), "--token", "tok-AAAA"))
	b, _ := os.ReadFile(filepath.Join(root, "etc/systemd/system/mimas-node.service"))
	unit := string(b)
	for _, bad := range []string{"StateDirectory=mimas-node\n", "ConfigurationDirectory="} {
		if strings.Contains(unit, bad) {
			t.Errorf("unit hands an installer directory to the agent: %q", strings.TrimSpace(bad))
		}
	}
	for _, want := range []string{"StateDirectory=mimas-node/agent\n", "ReadWritePaths=-/etc/mimas-node/identity\n"} {
		if !strings.Contains(unit, want) {
			t.Errorf("unit lacks %q", strings.TrimSpace(want))
		}
	}
	// start limits belong to [Unit]; in [Service] systemd ignores them
	unitSec, _, _ := strings.Cut(unit, "[Service]")
	if !strings.Contains(unitSec, "StartLimitIntervalSec=") || !strings.Contains(unitSec, "StartLimitBurst=") {
		t.Errorf("StartLimit* not in [Unit]:\n%s", unit)
	}
	st, _ := os.Stat(filepath.Join(root, "etc/mimas-node"))
	if st.Mode().Perm() != 0o755 {
		t.Errorf("/etc/mimas-node mode %v, want 0755 (root-owned; the agent only needs to traverse it)", st.Mode().Perm())
	}
	id, err := os.Stat(filepath.Join(root, "etc/mimas-node/identity"))
	if err != nil || id.Mode().Perm() != 0o700 {
		t.Errorf("identity directory for the agent: %v %v", err, id)
	}
}

// Unit hardening (A0-04 finding: systemd-analyze security 8.3 EXPOSED). The
// real effect — exposure score and which writes the agent can still do — is
// measured on the test VPS (spikes/a0-04-installer/vps-test.sh, step 7).
func TestAgentUnitIsHardened(t *testing.T) {
	r, root := newRelease(t), t.TempDir()
	mustOK(t, install(t, r, root, r.publish(t, "0.1.0")))
	b, _ := os.ReadFile(filepath.Join(root, "etc/systemd/system/mimas-node.service"))
	unit := string(b)
	for _, want := range []string{
		"User=mimas-node", "Group=mimas-node",
		"CapabilityBoundingSet=CAP_NET_BIND_SERVICE", "AmbientCapabilities=CAP_NET_BIND_SERVICE",
		"NoNewPrivileges=true", "ProtectSystem=strict", "ProtectHome=true", "PrivateTmp=true",
		"PrivateDevices=true", "ProtectKernelTunables=true", "ProtectKernelModules=true",
		"ProtectKernelLogs=true", "ProtectControlGroups=true", "ProtectClock=true",
		"ProtectHostname=true", "ProtectProc=invisible", "ProcSubset=pid",
		"RestrictNamespaces=true", "RestrictRealtime=true", "RestrictSUIDSGID=true",
		"LockPersonality=true", "MemoryDenyWriteExecute=true", "RemoveIPC=true",
		"KeyringMode=private", "UMask=0077",
		"RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK",
		"SystemCallArchitectures=native", "SystemCallFilter=@system-service",
		"SystemCallFilter=~@privileged", "SystemCallErrorNumber=EPERM",
	} {
		if !strings.Contains(unit, "\n"+want+"\n") {
			t.Errorf("unit lacks %s", want)
		}
	}
}

// A re-run that changes nothing must not restart the running agent (it would
// drop active connections); an upgrade or rollback must.
func TestRestartOnlyWhenSomethingChanged(t *testing.T) {
	r, root := newRelease(t), t.TempDir()
	u := r.publish(t, "0.1.0")
	if res := install(t, r, root, u); !strings.Contains(res.output, "service restart: yes") {
		t.Fatalf("fresh install must (re)start the service:\n%s", res.output)
	}
	if res := install(t, r, root, u); !strings.Contains(res.output, "service restart: not needed") {
		t.Fatalf("no-op re-run restarted the service:\n%s", res.output)
	}
	if res := install(t, r, root, r.publish(t, "0.2.0")); !strings.Contains(res.output, "service restart: yes") {
		t.Fatalf("upgrade must restart the service:\n%s", res.output)
	}
}
