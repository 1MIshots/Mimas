//go:build vpsdrill

package e2e

import (
	"bufio"
	"context"
	"crypto/sha256"
	_ "embed"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
	"time"
)

//go:embed testdata/restore-host.sh
var drillScript string

func sendDrill(t *testing.T, w io.Writer, msg any) {
	t.Helper()
	if err := json.NewEncoder(w).Encode(msg); err != nil {
		t.Fatal(err)
	}
}

func readDrill(t *testing.T, r *bufio.Scanner, msg any) {
	t.Helper()
	if !r.Scan() {
		t.Fatalf("drill exchange stopped: %v", r.Err())
	}
	if err := json.Unmarshal(r.Bytes(), msg); err != nil {
		// Never print protocol records (including the temporary age identity).
		if strings.HasPrefix(r.Text(), "--- FAIL:") && r.Scan() {
			where := regexp.MustCompile(`[a-z_]+_test\.go:[0-9]+`).FindString(r.Text())
			t.Fatalf("worker failed at %s while waiting for %T", where, msg)
		}
		t.Fatalf("expected %T, got non-protocol output", msg)
	}
}

func drillReader(r io.Reader) *bufio.Scanner {
	s := bufio.NewScanner(r)
	s.Buffer(nil, 8<<20)
	return s
}

// TestRestoreOnVPS only runs by explicit opt-in. The host cannot select a
// signing key, local file, SSH destination, command, or epoch.
func TestRestoreOnVPS(t *testing.T) {
	if os.Getenv("MIMAS_VPS_DRILL") != "mimas-test" {
		t.Skip("requires explicit mimas-test opt-in")
	}
	op := newDrillOperator(t)
	dir := op.dir
	linux := func(name string, args ...string) []byte {
		t.Helper()
		path := filepath.Join(dir, name)
		cmd := exec.CommandContext(t.Context(), "go", append([]string{args[0], "-o", path}, args[1:]...)...)
		cmd.Env = append(os.Environ(), "GOOS=linux", "GOARCH=amd64", "CGO_ENABLED=0")
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("build %s: %v %s", name, err, out)
		}
		return readDrillFile(t, path)
	}
	panel := linux("panel", "build", "-trimpath", "-ldflags=-s -w", "../cmd/mimas-panel")
	worker := linux("worker", "test", "-c", "-tags=vpsdrill", "-trimpath", "-ldflags=-s -w")
	script := strings.ReplaceAll(drillScript, "\r\n", "\n")
	command := fmt.Sprintf("test ! -e /run/mimas-step11 && ! getent passwd mimas-step11 >/dev/null && "+
		"sudo -n systemd-run --quiet --collect --wait --pipe --expand-environment=no "+
		"--unit=mimas-step11 -p DynamicUser=yes -p PrivateTmp=yes -p PrivateNetwork=yes -p ProtectHome=yes "+
		"-p RuntimeDirectory=mimas-step11 -p RuntimeDirectoryMode=0700 "+
		"-p MemoryMax=280M -p CPUQuota=75%% -p RuntimeMaxSec=420 /bin/sh -c '%s' step11 %d %d %x %x",
		strings.ReplaceAll(script, "'", "'\\''"), len(panel), len(worker), sha256.Sum256(panel), sha256.Sum256(worker))
	ctx, cancel := context.WithTimeout(t.Context(), 8*time.Minute)
	defer cancel()
	cmd := exec.CommandContext(ctx, "ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=10", "mimas-test", command)
	cmd.Stderr = os.Stderr
	in, err := cmd.StdinPipe()
	if err != nil {
		t.Fatal(err)
	}
	out, err := cmd.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err = cmd.Start(); err != nil {
		t.Fatal(err)
	}
	defer func() {
		in.Close()
		if cmd.ProcessState == nil {
			out.Close()
			cmd.Wait()
		}
	}()
	t.Log("sending Linux binaries to private service")
	for _, data := range [][]byte{panel, worker} {
		if _, err := in.Write(data); err != nil {
			t.Fatal(err)
		}
	}
	r := drillReader(out)
	sendDrill(t, in, op.setup)
	var copy drillCopy
	readDrill(t, r, &copy)
	op.store(copy)
	sendDrill(t, in, copy.Digest)
	var status string
	readDrill(t, r, &status)
	if status != "source stopped" {
		t.Fatal("no confirmation of source shutdown")
	}
	sendDrill(t, in, op.retrieve())
	var ask drillChallenge
	readDrill(t, r, &ask)
	sendDrill(t, in, op.sign(ask))
	in.Close()
	var result drillResult
	readDrill(t, r, &result)
	if result.RestoreMS <= 0 || result.ReadyMS < result.RestoreMS || result.AccessMS < result.ReadyMS {
		t.Fatal("invalid timings")
	}
	if !r.Scan() || r.Text() != "PASS" || r.Scan() || r.Err() != nil {
		t.Fatal("worker did not finish cleanly")
	}
	if err := cmd.Wait(); err != nil {
		t.Fatal(err)
	}
	t.Logf("restore %d ms, from source stop to ready %d ms, to renewed leases on both nodes %d ms", result.RestoreMS, result.ReadyMS, result.AccessMS)
}
