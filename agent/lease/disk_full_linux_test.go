//go:build linux

package lease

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

// The same isolation as agent/journal and agent/accounting: every mount is
// inside a fresh, private mount namespace; the normal path maps the calling
// user to namespace root. MIMAS_JOURNAL_ALLOW_SUDO_NAMESPACE=1 lets CI use a
// mount-only namespace through passwordless sudo, and
// MIMAS_JOURNAL_DISK_FULL_REQUIRED=1 turns a missing fixture into a failure.
func diskFullNamespace(t *testing.T) []string {
	t.Helper()
	choices := [][]string{{"unshare", "--user", "--map-root-user", "--mount", "--propagation", "private"}}
	if os.Getenv("MIMAS_JOURNAL_ALLOW_SUDO_NAMESPACE") == "1" {
		choices = append(choices, []string{"sudo", "-n", "unshare", "--mount", "--propagation", "private"})
	}
	var failures []string
	for _, args := range choices {
		timed, cancel := context.WithTimeout(ctx, 10*time.Second)
		out, err := exec.CommandContext(timed, args[0], append(args[1:], "true")...).CombinedOutput()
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

var diskFullOperations = []string{"install", "renew", "bind", "rebind"}

func TestLeaseStoreOnFullFilesystem(t *testing.T) {
	namespace := diskFullNamespace(t)
	executable, err := os.Executable()
	check(t, err)
	parentNamespace, err := os.Readlink("/proc/self/ns/mnt")
	check(t, err)
	for _, operation := range diskFullOperations {
		t.Run(operation, func(t *testing.T) {
			timed, cancel := context.WithTimeout(ctx, 30*time.Second)
			defer cancel()
			mount := t.TempDir()
			env := []string{"MIMAS_LEASE_FULL_OPERATION=" + operation, "MIMAS_LEASE_FULL_MOUNT=" + mount,
				"MIMAS_LEASE_PARENT_MOUNT_NS=" + parentNamespace}
			child := []string{executable, "-test.run=^TestLeaseDiskFullChild$", "-test.count=1", "-test.v"}
			args := append(append(append(append([]string{}, namespace[1:]...), "env"), env...), child...)
			out, err := exec.CommandContext(timed, namespace[0], args...).CombinedOutput()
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

func TestLeaseDiskFullFixtureCannotSilentlySkipWhenRequired(t *testing.T) {
	executable, err := os.Executable()
	check(t, err)
	for _, required := range []string{"0", "1"} {
		t.Run(required, func(t *testing.T) {
			timed, cancel := context.WithTimeout(ctx, 10*time.Second)
			defer cancel()
			cmd := exec.CommandContext(timed, executable, "-test.run=^TestLeaseStoreOnFullFilesystem$", "-test.v")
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
func TestLeaseDiskFullChild(t *testing.T) {
	operation, mount := os.Getenv("MIMAS_LEASE_FULL_OPERATION"), os.Getenv("MIMAS_LEASE_FULL_MOUNT")
	if operation == "" {
		return
	}
	namespace, err := os.Readlink("/proc/self/ns/mnt")
	parentNamespace := os.Getenv("MIMAS_LEASE_PARENT_MOUNT_NS")
	if mount == "" || err != nil || parentNamespace == "" || namespace == parentNamespace {
		t.Fatal("refusing to mount outside a separate mount namespace")
	}
	check(t, unix.Mount("tmpfs", mount, "tmpfs", unix.MS_NODEV|unix.MS_NOSUID|unix.MS_NOEXEC, "size=4194304,nr_inodes=1024,mode=0700"))
	defer func() {
		if err := unix.Unmount(mount, 0); err != nil {
			t.Error(err)
		}
	}()
	dir := filepath.Join(mount, "leases")
	s, err := Create(ctx, dir, node, maxTTL)
	check(t, err)
	defer s.Close()
	check(t, s.BindEngine(ctx, engineA))
	_, err = s.Install(ctx, grant(ttl), receipt)
	check(t, err)
	before, err := load(ctx, s.db)
	check(t, err)
	// Empty the WAL so the next transaction must allocate real pages.
	var busy, frames, checkpointed int
	if err := s.db.QueryRow(`PRAGMA wal_checkpoint(TRUNCATE)`).Scan(&busy, &frames, &checkpointed); err != nil || busy != 0 {
		t.Fatalf("checkpoint: %d %v", busy, err)
	}
	fillFilesystem(t, mount)
	carol := Grant{User: "carol", Version: 1, TTL: ttl, Expires: t0.Add(ttl)}
	renewal := Grant{User: "alice", Version: 7, TTL: ttl, Expires: t0.Add(ttl + 10*time.Minute)}
	renewedAt := at(10*time.Minute, 1000*time.Second+10*time.Minute, bootA, true)
	switch operation {
	case "install":
		if l, err := s.Install(ctx, carol, receipt); !diskFull(err) || l != (Lease{}) {
			t.Fatalf("full disk returned a lease: %+v %v", l, err)
		}
	case "renew":
		if l, err := s.Install(ctx, renewal, renewedAt); !diskFull(err) || l != (Lease{}) {
			t.Fatalf("full disk returned a renewal: %+v %v", l, err)
		}
	case "bind":
		if err := s.BindEngine(ctx, engineB); !diskFull(err) {
			t.Fatalf("full disk bound an engine: %v", err)
		}
	case "rebind":
		if e, err := s.EngineLeases(ctx, engineA, rebootClock); !diskFull(err) || e.NotAfterBoot != nil {
			t.Fatalf("full disk returned deadlines: %+v %v", e, err)
		}
	default:
		t.Fatal("unknown disk-full operation")
	}
	check(t, os.Remove(filepath.Join(mount, "filler")))
	check(t, s.Close())
	reopened, err := Open(ctx, dir, node, maxTTL)
	check(t, err)
	defer reopened.Close()
	after, err := load(ctx, reopened.db)
	check(t, err)
	if !reflect.DeepEqual(before, after) {
		t.Fatalf("a failed transaction changed durable state:\nbefore %+v\nafter  %+v", before, after)
	}
	// The same operation succeeds once there is room again.
	switch operation {
	case "install":
		_, err = reopened.Install(ctx, carol, receipt)
		check(t, err)
		stored(t, reopened, "carol")
	case "renew":
		l, err := reopened.Install(ctx, renewal, renewedAt)
		check(t, err)
		if stored(t, reopened, "alice") != l {
			t.Fatal("renewal not stored")
		}
	case "bind":
		check(t, reopened.BindEngine(ctx, engineB))
		if _, err := reopened.EngineLeases(ctx, engineA, receipt); !errors.Is(err, ErrEngine) {
			t.Fatalf("old engine still served: %v", err)
		}
	case "rebind":
		e, err := reopened.EngineLeases(ctx, engineA, rebootClock)
		check(t, err)
		if e.NotAfterBoot["alice"] != 30*time.Second+45*time.Minute || stored(t, reopened, "alice").BootID != bootB {
			t.Fatalf("rebinding after recovery: %+v", e)
		}
	}
	t.Log("kernel ENOSPC verified; recovered " + operation)
}

// diskFull accepts only SQLite's own report of a full disk, never the
// store's ErrFull or any unrelated error.
func diskFull(err error) bool {
	return err != nil && !errors.Is(err, ErrFull) && strings.Contains(err.Error(), "disk is full")
}

func fillFilesystem(t *testing.T, dir string) {
	t.Helper()
	f, err := os.Create(filepath.Join(dir, "filler"))
	check(t, err)
	defer f.Close()
	page := make([]byte, 4096)
	for range 1025 { // bounded to slightly more than the entire 4 MiB mount
		if _, err = f.Write(page); err != nil {
			break
		}
	}
	if !errors.Is(err, syscall.ENOSPC) {
		t.Fatalf("filler did not reach kernel ENOSPC: %v", err)
	}
	// Independently prove there is no page for a different file.
	probe, err := os.Create(filepath.Join(dir, "probe"))
	check(t, err)
	_, err = probe.Write(page)
	_ = probe.Close()
	if !errors.Is(err, syscall.ENOSPC) {
		t.Fatalf("independent write did not hit kernel ENOSPC: %v", err)
	}
}
