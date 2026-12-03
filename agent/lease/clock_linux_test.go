//go:build linux

package lease

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"strings"
	"testing"
	"time"
)

func TestKernelClockReading(t *testing.T) {
	first, err := ReadClock()
	if err != nil {
		t.Fatal(err)
	}
	raw, err := os.ReadFile("/proc/sys/kernel/random/boot_id")
	if err != nil || first.BootID != strings.TrimSpace(string(raw)) {
		t.Fatalf("boot id %q, kernel %q %v", first.BootID, raw, err)
	}
	time.Sleep(30 * time.Millisecond)
	second, err := ReadClock()
	if err != nil {
		t.Fatal(err)
	}
	if second.BootID != first.BootID || second.Boot < first.Boot+20*time.Millisecond || first.Boot <= 0 {
		t.Fatalf("boot clock %+v then %+v", first, second)
	}
	if strings.Contains(first.Wall.String(), "m=") {
		t.Fatalf("wall time keeps a monotonic reading: %s", first.Wall)
	}
	// Same rule as systemd's NTPSynchronized; compare where timedatectl works.
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	out, err := exec.CommandContext(ctx, "timedatectl", "show", "-p", "NTPSynchronized", "--value").Output()
	if err != nil {
		t.Logf("kernel says synchronized=%v; timedatectl unavailable: %v", first.WallSynced, err)
		return
	}
	if want := strings.TrimSpace(string(out)) == "yes"; want != first.WallSynced {
		t.Fatalf("synchronized=%v, timedatectl NTPSynchronized=%s", first.WallSynced, out)
	}
	t.Logf("synchronized=%v agrees with timedatectl", first.WallSynced)
}

// Each child runs in a fresh time namespace whose boot clock (CLOCK_BOOTTIME,
// and with it /proc/uptime) is shifted; the wall clock and boot id are the
// host's. The normal path maps the calling user to namespace root. CI may
// allow passwordless sudo where unprivileged user namespaces are refused.
func timeNamespace(t *testing.T) []string {
	t.Helper()
	choices := [][]string{{"unshare", "--user", "--map-root-user", "--time", "--fork"}}
	if os.Getenv("MIMAS_LEASE_ALLOW_SUDO_NAMESPACE") == "1" {
		choices = append(choices, []string{"sudo", "-n", "unshare", "--time", "--fork"})
	}
	var failures []string
	for _, args := range choices {
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		out, err := exec.CommandContext(ctx, args[0], append(args[1:], "--boottime", "1", "true")...).CombinedOutput()
		cancel()
		if err == nil {
			return args
		}
		failures = append(failures, fmt.Sprintf("%s: %v %s", args[0], err, out))
	}
	message := "time namespace unavailable: " + strings.Join(failures, "; ")
	if os.Getenv("MIMAS_LEASE_TIME_NAMESPACE_REQUIRED") == "1" {
		t.Fatal(message)
	}
	t.Skip(message)
	return nil
}

type childResult struct {
	Clock  Clock  `json:"clock"`
	Lease  Lease  `json:"lease"`
	Status Status `json:"status"`
}

// inNamespace runs TestLeaseTimeNamespaceChild with the boot clock shifted
// by offset (whole seconds, zero or more).
func inNamespace(t *testing.T, namespace []string, offset time.Duration, mode string, l Lease) childResult {
	t.Helper()
	executable, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	data, err := json.Marshal(l)
	if err != nil {
		t.Fatal(err)
	}
	vars := []string{"MIMAS_LEASE_CHILD=" + mode, "MIMAS_LEASE_CHILD_LEASE=" + string(data)}
	args := append(append([]string{}, namespace[1:]...), "--boottime", fmt.Sprint(int64(offset/time.Second)))
	// sudo need not preserve arbitrary environment variables.
	args = append(append(args, "env"), vars...)
	args = append(args, executable, "-test.run=^TestLeaseTimeNamespaceChild$", "-test.count=1", "-test.v")
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	out, err := exec.CommandContext(ctx, namespace[0], args...).CombinedOutput()
	_, line, found := strings.Cut(string(out), "LEASE-CHILD ")
	if err != nil || !found {
		t.Fatalf("namespace child: %v\n%s", err, out)
	}
	line, _, _ = strings.Cut(line, "\n")
	var r childResult
	if err := json.Unmarshal([]byte(line), &r); err != nil {
		t.Fatalf("namespace child output %q: %v", line, err)
	}
	return r
}

func TestKernelBootClockInTimeNamespace(t *testing.T) {
	namespace := timeNamespace(t)
	const shift = 2 * time.Hour
	host, err := ReadClock()
	if err != nil {
		t.Fatal(err)
	}
	// The host clock may itself be unsynchronized; acceptance is not what
	// this test checks, so the reading is taken as synchronized here.
	host.WallSynced = true
	l, err := Accept(Grant{User: "alice", Version: 1, TTL: time.Hour, Expires: host.Wall.Add(time.Hour)}, 24*time.Hour, host)
	if err != nil {
		t.Fatal(err)
	}

	t.Run("no shift keeps the lease", func(t *testing.T) {
		r := inNamespace(t, namespace, 0, "check", l)
		if r.Clock.BootID != host.BootID || r.Clock.Boot < host.Boot || r.Clock.Boot > host.Boot+time.Minute {
			t.Fatalf("child clock %+v, host %+v", r.Clock, host)
		}
		if r.Status.State != Valid || r.Status.Remaining < 58*time.Minute {
			t.Fatalf("status %+v", r.Status)
		}
	})

	t.Run("boot clock ahead of the TTL expires despite the wall clock", func(t *testing.T) {
		r := inNamespace(t, namespace, shift, "check", l)
		if r.Clock.BootID != host.BootID || r.Clock.Boot < host.Boot+shift || r.Clock.Boot > host.Boot+shift+time.Minute {
			t.Fatalf("namespace did not shift /proc/uptime: child %+v, host %+v", r.Clock, host)
		}
		if r.Status.State != Expired {
			t.Fatalf("status %+v at boot %v (lease to %v, wall %v synced=%v)", r.Status, r.Clock.Boot, l.NotAfterBoot, r.Clock.Wall, r.Clock.WallSynced)
		}
		t.Logf("same wall clock, boot clock +%v: %s", shift, r.Status.Reason)
	})

	t.Run("boot clock behind the receipt expires", func(t *testing.T) {
		// Received where the boot clock reads two hours more than here.
		r := inNamespace(t, namespace, shift, "accept", Lease{})
		if r.Lease.BootID != host.BootID || r.Lease.BoundBoot < host.Boot+shift {
			t.Fatalf("lease taken in the namespace: %+v", r.Lease)
		}
		now, err := ReadClock()
		if err != nil {
			t.Fatal(err)
		}
		s := r.Lease.Status(now)
		if s.State != Expired || s.Reason != "boot clock went backwards" {
			t.Fatalf("status %+v at boot %v for a lease bound at %v", s, now.Boot, r.Lease.BoundBoot)
		}
	})
}

func TestTimeNamespaceFixtureCannotSilentlySkipWhenRequired(t *testing.T) {
	executable, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	for _, required := range []string{"0", "1"} {
		t.Run(required, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
			defer cancel()
			cmd := exec.CommandContext(ctx, executable, "-test.run=^TestKernelBootClockInTimeNamespace$", "-test.v")
			// No unshare on PATH and no privileged fallback.
			cmd.Env = append(os.Environ(), "PATH="+t.TempDir(), "MIMAS_LEASE_ALLOW_SUDO_NAMESPACE=0",
				"MIMAS_LEASE_TIME_NAMESPACE_REQUIRED="+required)
			out, err := cmd.CombinedOutput()
			if !strings.Contains(string(out), "time namespace unavailable") {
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

// Called only inside the time namespace.
func TestLeaseTimeNamespaceChild(t *testing.T) {
	mode := os.Getenv("MIMAS_LEASE_CHILD")
	if mode == "" {
		return
	}
	now, err := ReadClock()
	if err != nil {
		t.Fatal(err)
	}
	var r childResult
	r.Clock = now
	switch mode {
	case "check":
		if err := json.Unmarshal([]byte(os.Getenv("MIMAS_LEASE_CHILD_LEASE")), &r.Lease); err != nil {
			t.Fatal(err)
		}
		r.Status = r.Lease.Status(now)
	case "accept":
		now.WallSynced = true
		r.Lease, err = Accept(Grant{User: "alice", Version: 1, TTL: time.Hour, Expires: now.Wall.Add(time.Hour)}, 24*time.Hour, now)
		if err != nil {
			t.Fatal(err)
		}
	default:
		t.Fatalf("unknown mode %q", mode)
	}
	data, err := json.Marshal(r)
	if err != nil {
		t.Fatal(err)
	}
	fmt.Printf("LEASE-CHILD %s\n", data)
}
