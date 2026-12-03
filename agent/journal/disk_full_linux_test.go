//go:build linux

package journal

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"

	"golang.org/x/sys/unix"
)

// Every mount is inside a fresh, private mount namespace. The normal path
// also maps the calling user to namespace root; no host-root mount is made.
// CI may explicitly allow passwordless sudo for a mount-only namespace on
// hosts that disallow unprivileged user namespaces (Ubuntu AppArmor).
func diskFullNamespace(t *testing.T) []string {
	t.Helper()
	choices := [][]string{{"unshare", "--user", "--map-root-user", "--mount", "--propagation", "private"}}
	if os.Getenv("MIMAS_JOURNAL_ALLOW_SUDO_NAMESPACE") == "1" {
		choices = append(choices, []string{"sudo", "-n", "unshare", "--mount", "--propagation", "private"})
	}
	var failures []string
	for _, args := range choices {
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		out, err := exec.CommandContext(ctx, args[0], append(args[1:], "true")...).CombinedOutput()
		cancel()
		if err == nil {
			return args
		}
		failures = append(failures, fmt.Sprintf("%s: %v %s", args[0], err, out))
	}
	message := "private mount namespace unavailable: " + strings.Join(failures, "; ")
	if os.Getenv("MIMAS_JOURNAL_DISK_FULL_REQUIRED") == "1" {
		t.Fatal(message)
	}
	t.Skip(message)
	return nil
}

func TestJournalOnFullFilesystem(t *testing.T) {
	namespace := diskFullNamespace(t)
	executable, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	parentNamespace, err := os.Readlink("/proc/self/ns/mnt")
	if err != nil {
		t.Fatal(err)
	}
	// Each boundary has a separate full filesystem and an independent seed.
	for _, operation := range []string{"intent", "result", "floor", "prune"} {
		t.Run(operation, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
			defer cancel()
			args := append(append([]string{}, namespace[1:]...), executable,
				"-test.run=^TestJournalDiskFullChild$", "-test.count=1", "-test.v")
			mount := t.TempDir()
			cmd := exec.CommandContext(ctx, namespace[0], args...)
			cmd.Env = append(os.Environ(), "MIMAS_JOURNAL_FULL_OPERATION="+operation, "MIMAS_JOURNAL_FULL_MOUNT="+mount,
				"MIMAS_JOURNAL_PARENT_MOUNT_NS="+parentNamespace)
			// sudo need not preserve arbitrary environment variables.
			if namespace[0] == "sudo" {
				args = append(append([]string{}, namespace[1:]...), "env",
					"MIMAS_JOURNAL_FULL_OPERATION="+operation, "MIMAS_JOURNAL_FULL_MOUNT="+mount,
					"MIMAS_JOURNAL_PARENT_MOUNT_NS="+parentNamespace,
					executable, "-test.run=^TestJournalDiskFullChild$", "-test.count=1", "-test.v")
				cmd = exec.CommandContext(ctx, namespace[0], args...)
			}
			out, err := cmd.CombinedOutput()
			if err != nil || !strings.Contains(string(out), "kernel ENOSPC verified; recovered "+operation) {
				t.Fatalf("disk-full child: %v\n%s", err, out)
			}
			if files, err := os.ReadDir(mount); err != nil || len(files) != 0 {
				t.Fatalf("private filesystem leaked into the parent namespace: %v %v", files, err)
			}
			t.Log(strings.TrimSpace(string(out)))
		})
	}
}

func TestDiskFullFixtureCannotSilentlySkipWhenRequired(t *testing.T) {
	executable, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	for _, required := range []string{"0", "1"} {
		t.Run(required, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
			defer cancel()
			cmd := exec.CommandContext(ctx, executable, "-test.run=^TestJournalOnFullFilesystem$", "-test.v")
			// No unshare on PATH, and no privileged fallback: a deterministic
			// unavailable fixture rather than depending on the host's policy.
			cmd.Env = append(os.Environ(), "PATH="+t.TempDir(), "MIMAS_JOURNAL_ALLOW_SUDO_NAMESPACE=0",
				"MIMAS_JOURNAL_DISK_FULL_REQUIRED="+required)
			out, err := cmd.CombinedOutput()
			if !strings.Contains(string(out), "private mount namespace unavailable") {
				t.Fatalf("unexpected fixture failure: %v %s", err, out)
			}
			if required == "1" {
				if err == nil || !strings.Contains(string(out), "--- FAIL:") {
					t.Fatalf("required fixture silently skipped: %v %s", err, out)
				}
			} else if err != nil || !strings.Contains(string(out), "--- SKIP:") {
				t.Fatalf("optional fixture did not report its skip: %v %s", err, out)
			}
		})
	}
}

// Called only by the isolated child. Linux discards the private mount on
// exit even if this process fails before the normal unmount.
func TestJournalDiskFullChild(t *testing.T) {
	operation, mount := os.Getenv("MIMAS_JOURNAL_FULL_OPERATION"), os.Getenv("MIMAS_JOURNAL_FULL_MOUNT")
	if operation == "" {
		return
	}
	if mount == "" {
		t.Fatal("missing private mountpoint")
	}
	namespace, err := os.Readlink("/proc/self/ns/mnt")
	parentNamespace := os.Getenv("MIMAS_JOURNAL_PARENT_MOUNT_NS")
	if err != nil || parentNamespace == "" || namespace == parentNamespace {
		t.Fatal("refusing to mount outside a separate mount namespace")
	}
	if err := unix.Mount("tmpfs", mount, "tmpfs", unix.MS_NODEV|unix.MS_NOSUID|unix.MS_NOEXEC, "size=4194304,nr_inodes=1024,mode=0700"); err != nil {
		t.Fatal(err)
	}
	defer func() {
		if err := unix.Unmount(mount, 0); err != nil {
			t.Error(err)
		}
	}()
	ctx := context.Background()
	dir := filepath.Join(mount, "state")
	s, err := Create(ctx, dir, testIdentity)
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	first := mustPrepare(t, s, testCommand(1))
	saved := mustComplete(t, s, first)
	if err := s.Confirm(ctx, saved.Ref, saved.Result); err != nil {
		t.Fatal(err)
	}
	saved.Confirmed = true
	uncertain := mustPrepare(t, s, testCommand(2))
	fresh := testCommand(3)
	before := statsOf(t, s)
	// Empty the WAL so the next transaction must allocate real pages.
	var busy, frames, checkpointed int
	if err := s.db.QueryRow(`PRAGMA wal_checkpoint(TRUNCATE)`).Scan(&busy, &frames, &checkpointed); err != nil || busy != 0 {
		t.Fatalf("checkpoint: %d %v", busy, err)
	}
	fillFilesystem(t, mount)
	switch operation {
	case "intent":
		r, err := s.Prepare(ctx, fresh)
		if err == nil || r != (Receipt{}) {
			t.Fatalf("full disk granted an intent receipt: %+v %v", r, err)
		}
	case "result":
		e, err := s.Complete(ctx, uncertain.Permit, Result{State: Applied})
		if err == nil || e != (Entry{}) {
			t.Fatalf("full disk claimed a result: %+v %v", e, err)
		}
	case "floor":
		if err := s.AdvanceFloor(ctx, 1, 4, nil); err == nil {
			t.Fatal("full disk reported a committed floor")
		}
	case "prune":
		if n, err := s.Prune(ctx); err == nil || n != 0 {
			t.Fatalf("full disk reported a purge: %d %v", n, err)
		}
	default:
		t.Fatal("unknown disk-full operation")
	}
	if err := os.Remove(filepath.Join(mount, "filler")); err != nil {
		t.Fatal(err)
	}
	if err := s.Close(); err != nil {
		t.Fatal(err)
	}
	reopened, err := Open(ctx, dir, testIdentity)
	if err != nil {
		t.Fatal(err)
	}
	defer reopened.Close()
	if after := statsOf(t, reopened); after != before {
		t.Fatalf("failed transaction changed durable state: before %+v after %+v", before, after)
	}
	for _, c := range []Command{saved.Command, uncertain.Command} {
		r := mustPrepare(t, reopened, c)
		if r.Permit != nil || !sameCommand(r.Command, c) || (c.Seq == 1 && (r.Result != saved.Result || !r.Confirmed)) || (c.Seq == 2 && r.State != NeedsCheck) {
			t.Fatalf("disk-full recovery lost/repeated a prior command: %+v", r)
		}
	}
	results, err := reopened.Reconcile(ctx, 1, []Ref{saved.Ref, uncertain.Ref})
	if err != nil || len(results) != 1 || !sameCommand(results[0].Command, saved.Command) || results[0].Result != saved.Result || !results[0].Confirmed {
		t.Fatalf("disk-full recovery invented/lost a result: %+v %v", results, err)
	}
	r := mustPrepare(t, reopened, fresh)
	if r.Permit == nil {
		t.Fatal("journal did not resume after freeing space")
	}
	mustComplete(t, reopened, r)
	t.Log("kernel ENOSPC verified; recovered " + operation)
}

func fillFilesystem(t *testing.T, dir string) {
	t.Helper()
	f, err := os.Create(filepath.Join(dir, "filler"))
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	page := make([]byte, 4096)
	for range 1025 { // bounded to slightly more than the entire 4 MiB mount
		_, err = f.Write(page)
		if err != nil {
			break
		}
	}
	if !errors.Is(err, syscall.ENOSPC) {
		t.Fatalf("filler did not reach kernel ENOSPC: %v", err)
	}
	// Independently prove there is no page for a different file on this mount.
	probe, err := os.Create(filepath.Join(dir, "probe"))
	if err != nil {
		t.Fatal(err)
	}
	_, err = probe.Write(page)
	_ = probe.Close()
	if !errors.Is(err, syscall.ENOSPC) {
		t.Fatalf("independent write did not hit kernel ENOSPC: %v", err)
	}
}
