//go:build linux

package accounting

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"syscall"
	"testing"
	"time"

	"golang.org/x/sys/unix"
)

// The same isolation as agent/journal: every mount is inside a fresh,
// private mount namespace; the normal path maps the calling user to
// namespace root. MIMAS_JOURNAL_ALLOW_SUDO_NAMESPACE=1 lets CI use a
// mount-only namespace through passwordless sudo where unprivileged user
// namespaces are disallowed. MIMAS_JOURNAL_DISK_FULL_REQUIRED=1 turns a
// missing fixture into a failure instead of a skip.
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

var diskFullOperations = []string{"run", "record", "begin", "complete", "finalize", "ack"}

func TestAccountingOnFullFilesystem(t *testing.T) {
	namespace := diskFullNamespace(t)
	executable, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	parentNamespace, err := os.Readlink("/proc/self/ns/mnt")
	if err != nil {
		t.Fatal(err)
	}
	// Each write boundary has its own full filesystem and its own state.
	for _, operation := range diskFullOperations {
		t.Run(operation, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
			defer cancel()
			mount := t.TempDir()
			env := []string{"MIMAS_ACCOUNTING_FULL_OPERATION=" + operation, "MIMAS_ACCOUNTING_FULL_MOUNT=" + mount,
				"MIMAS_ACCOUNTING_PARENT_MOUNT_NS=" + parentNamespace}
			child := []string{executable, "-test.run=^TestAccountingDiskFullChild$", "-test.count=1", "-test.v"}
			args := append(append([]string{}, namespace[1:]...), child...)
			cmd := exec.CommandContext(ctx, namespace[0], args...)
			cmd.Env = append(os.Environ(), env...)
			if namespace[0] == "sudo" { // sudo need not preserve the environment
				args = append(append(append(append([]string{}, namespace[1:]...), "env"), env...), child...)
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

func TestAccountingDiskFullFixtureCannotSilentlySkipWhenRequired(t *testing.T) {
	executable, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	for _, required := range []string{"0", "1"} {
		t.Run(required, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
			defer cancel()
			cmd := exec.CommandContext(ctx, executable, "-test.run=^TestAccountingOnFullFilesystem$", "-test.v")
			// No unshare on PATH and no privileged fallback: a deterministic
			// unavailable fixture rather than the host's policy.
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
func TestAccountingDiskFullChild(t *testing.T) {
	operation, mount := os.Getenv("MIMAS_ACCOUNTING_FULL_OPERATION"), os.Getenv("MIMAS_ACCOUNTING_FULL_MOUNT")
	if operation == "" {
		return
	}
	if mount == "" {
		t.Fatal("missing private mountpoint")
	}
	namespace, err := os.Readlink("/proc/self/ns/mnt")
	parentNamespace := os.Getenv("MIMAS_ACCOUNTING_PARENT_MOUNT_NS")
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
	dir := filepath.Join(mount, "state")
	s, err := Create(ctx, dir, identity, 64)
	check(t, err)
	defer s.Close()
	r, err := s.StartRun(ctx, []string{right, rightB})
	check(t, err)
	// Two batches (seq 1, 2), seq 1 acknowledged, a published mark (reading 1).
	complete(t, s, begin(t, s, r), map[string]Counters{right: {10, 20}, rightB: {1, 2}})
	check(t, s.Acknowledge(ctx, pending(t, s), 1))
	var ticket *Reading
	if operation == "complete" {
		ticket = begin(t, s, r) // reading 2 is active when the disk fills
	}
	unacked := pending(t, s)
	before, err := load(ctx, s.db)
	check(t, err)
	// Empty the WAL so the next transaction must allocate real pages.
	var busy, frames, checkpointed int
	if err := s.db.QueryRow(`PRAGMA wal_checkpoint(TRUNCATE)`).Scan(&busy, &frames, &checkpointed); err != nil || busy != 0 {
		t.Fatalf("checkpoint: %d %v", busy, err)
	}
	fillFilesystem(t, mount)
	grown := map[string]Counters{right: {15, 25}, rightB: {1, 2}}
	switch operation {
	case "run":
		if got, err := s.StartRun(ctx, []string{right}); !diskFull(err) || got != (Run{}) {
			t.Fatalf("full disk returned a launch identity: %+v %v", got, err)
		}
	case "record":
		if err := s.Record(ctx, r, grown); !diskFull(err) {
			t.Fatalf("full disk accepted a reading: %v", err)
		}
	case "begin":
		if got, err := s.BeginCollection(ctx, r); !diskFull(err) || got != nil {
			t.Fatalf("full disk returned a reading ticket: %+v %v", got, err)
		}
	case "complete":
		if err := s.CompleteCollection(ctx, ticket, grown); !diskFull(err) {
			t.Fatalf("full disk completed a reading: %v", err)
		}
	case "finalize":
		if err := s.Finalize(ctx, r, right, Counters{12, 20}); !diskFull(err) {
			t.Fatalf("full disk finalized a right: %v", err)
		}
	case "ack":
		if err := s.Acknowledge(ctx, unacked, 2); !diskFull(err) {
			t.Fatalf("full disk acknowledged a batch: %v", err)
		}
	default:
		t.Fatal("unknown disk-full operation")
	}
	if c := pending(t, s).Collected; operation == "complete" && c != nil {
		t.Fatalf("a failed completion published a mark: %+v", *c)
	}
	if err := os.Remove(filepath.Join(mount, "filler")); err != nil {
		t.Fatal(err)
	}
	check(t, s.Close())
	reopened, err := Open(ctx, dir, identity)
	check(t, err)
	defer reopened.Close()
	after, err := load(ctx, reopened.db)
	check(t, err)
	if !reflect.DeepEqual(before, after) {
		t.Fatalf("a failed transaction changed durable state:\nbefore %+v\nafter  %+v", before, after)
	}
	// Work resumes with the same numbers, each change exactly once.
	next := before.NextSeq + 1
	batch := func(want Batch) {
		t.Helper()
		got := pending(t, reopened).Batches
		last := got[len(got)-1]
		last.CounterEpoch, last.EngineRun = 0, ""
		if last != want {
			t.Fatalf("after recovery: %+v, want %+v", got, want)
		}
	}
	switch operation {
	case "run":
		r2, err := reopened.StartRun(ctx, []string{right})
		check(t, err)
		if r2.CounterEpoch != r.CounterEpoch+1 {
			t.Fatalf("epoch after recovery: %+v", r2)
		}
		batch(Batch{Seq: next + 1, Kind: "lost", EntitlementID: rightB, CumUp: 1, CumDown: 2})
	case "record":
		check(t, reopened.Record(ctx, r, grown))
		batch(Batch{Seq: next, Kind: "usage", EntitlementID: right, Up: 5, Down: 5, CumUp: 15, CumDown: 25})
	case "begin", "complete":
		if ticket != nil {
			if err := reopened.CompleteCollection(ctx, ticket, grown); !errors.Is(err, ErrReading) {
				t.Fatalf("a ticket of the closed handle completed: %v", err)
			}
		}
		fresh := begin(t, reopened, r)
		if fresh.id != before.Readings+1 {
			t.Fatalf("reading number after recovery: %d, before %d", fresh.id, before.Readings)
		}
		complete(t, reopened, fresh, grown)
		batch(Batch{Seq: next, Kind: "usage", EntitlementID: right, Up: 5, Down: 5, CumUp: 15, CumDown: 25})
		if c := pending(t, reopened).Collected; c == nil || *c != (Collection{ID: fresh.id, Through: next}) {
			t.Fatalf("mark after recovery: %+v", c)
		}
	case "finalize":
		check(t, reopened.Finalize(ctx, r, right, Counters{12, 20}))
		batch(Batch{Seq: next, Kind: "final", EntitlementID: right, Up: 2, Down: 0, CumUp: 12, CumDown: 20})
	case "ack":
		d := pending(t, reopened)
		check(t, reopened.Acknowledge(ctx, d, 2))
		if v := status(t, reopened); v.AckedSeq != 2 || v.Pending != 0 || v.NextSeq != before.NextSeq {
			t.Fatalf("after recovery: %+v", v)
		}
	}
	t.Log("kernel ENOSPC verified; recovered " + operation)
}

// diskFull accepts only SQLite's own report of a full disk, never the
// outbox's ErrFull or any unrelated error.
func diskFull(err error) bool {
	return err != nil && !errors.Is(err, ErrFull) && strings.Contains(err.Error(), "disk is full")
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
