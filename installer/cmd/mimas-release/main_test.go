package main

import (
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

// The release tool's output must be accepted by the real installer, and a key
// file must never be readable by others.
func TestKeygenSignInstallRoundTrip(t *testing.T) {
	if runtime.GOARCH != "amd64" && runtime.GOARCH != "arm64" {
		t.Skip("unsupported arch")
	}
	keys, rel, root := t.TempDir(), t.TempDir(), t.TempDir()
	pub, err := keygen(filepath.Join(keys, "release.key"))
	if err != nil {
		t.Fatal(err)
	}
	if st, _ := os.Stat(filepath.Join(keys, "release.key")); st.Mode().Perm() != 0o600 {
		t.Fatalf("key file mode %v", st.Mode().Perm())
	}
	if _, err := keygen(filepath.Join(keys, "release.key")); err == nil {
		t.Fatal("keygen overwrote an existing key")
	}
	art := filepath.Join(t.TempDir(), "mimas-node")
	os.WriteFile(art, []byte("#!/bin/sh\necho hi\n"), 0o755)
	arch := "linux-" + runtime.GOARCH
	if err := sign(filepath.Join(keys, "release.key"), "0.1.0", map[string]string{arch: art}, rel); err != nil {
		t.Fatal(err)
	}
	script, _ := filepath.Abs("../../mimas-node-install.sh")
	cmd := exec.Command("bash", script, "install", "--manifest", "file://"+filepath.Join(rel, "manifest"), "--trusted-key", pub)
	cmd.Env = append(os.Environ(), "MIMAS_ROOT="+root)
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("installer rejected a release made by the tool: %v\n%s", err, out)
	}
	if !strings.Contains(string(out), "signature OK") {
		t.Fatalf("unexpected output:\n%s", out)
	}
}

func TestSignRejectsBadVersionAndArch(t *testing.T) {
	keys := t.TempDir()
	keygen(filepath.Join(keys, "k"))
	art := filepath.Join(t.TempDir(), "a")
	os.WriteFile(art, []byte("x"), 0o644)
	if err := sign(filepath.Join(keys, "k"), "1.0", map[string]string{"linux-amd64": art}, t.TempDir()); err == nil {
		t.Error("version without patch accepted")
	}
	if err := sign(filepath.Join(keys, "k"), "1.0.0", map[string]string{"windows-amd64": art}, t.TempDir()); err == nil {
		t.Error("unsupported arch accepted")
	}
}
