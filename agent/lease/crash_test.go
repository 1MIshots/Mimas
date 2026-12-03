package lease

import (
	"bufio"
	"bytes"
	"context"
	"database/sql"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"
)

var crashPhases = []string{"before install commit", "installed", "engine bound", "before rebind commit", "rebound"}

var rebootClock = at(15*time.Minute, 30*time.Second, bootB, true)

// Called only as a child process that the parent kills with SIGKILL once it
// prints "ready": at a commit boundary or right after a commit.
func TestLeaseCrashChild(t *testing.T) {
	phase, dir := os.Getenv("MIMAS_LEASE_CRASH_PHASE"), os.Getenv("MIMAS_LEASE_CRASH_DIR")
	if phase == "" {
		return
	}
	ready := func() {
		fmt.Println("ready")
		for {
			time.Sleep(time.Hour)
		}
	}
	s, err := Create(ctx, dir, node, maxTTL)
	check(t, err)
	check(t, s.BindEngine(ctx, engineA))
	switch phase {
	case "before install commit":
		s.commit = func(*sql.Tx) error { ready(); return nil }
		s.Install(ctx, grant(ttl), receipt)
	case "installed":
		_, err = s.Install(ctx, grant(ttl), receipt)
		check(t, err)
	case "engine bound":
		check(t, s.BindEngine(ctx, engineB))
	case "before rebind commit", "rebound":
		_, err = s.Install(ctx, grant(ttl), receipt)
		check(t, err)
		if phase == "before rebind commit" {
			s.commit = func(*sql.Tx) error { ready(); return nil }
		}
		_, err = s.EngineLeases(ctx, engineA, rebootClock)
		check(t, err)
	default:
		t.Fatal(phase)
	}
	ready()
}

func TestProcessDeathKeepsLeasesConsistent(t *testing.T) {
	executable, err := os.Executable()
	check(t, err)
	for _, phase := range crashPhases {
		t.Run(phase, func(t *testing.T) {
			for range 2 {
				dir := filepath.Join(t.TempDir(), "leases")
				timed, cancel := context.WithTimeout(ctx, 20*time.Second)
				cmd := exec.CommandContext(timed, executable, "-test.run=^TestLeaseCrashChild$", "-test.count=1")
				cmd.Env = append(os.Environ(), "MIMAS_LEASE_CRASH_PHASE="+phase, "MIMAS_LEASE_CRASH_DIR="+dir)
				var stderr bytes.Buffer
				cmd.Stderr = &stderr
				out, err := cmd.StdoutPipe()
				check(t, err)
				check(t, cmd.Start())
				line, err := bufio.NewReader(out).ReadString('\n')
				if err != nil || line != "ready\n" {
					cmd.Process.Kill()
					cmd.Wait()
					cancel()
					t.Fatalf("%q %v %s", line, err, stderr.String())
				}
				check(t, cmd.Process.Kill())
				waitErr := cmd.Wait()
				cancel()
				if waitErr == nil {
					t.Fatal("no process death")
				}
				s, err := Open(ctx, dir, node, maxTTL)
				check(t, err)
				verifyAfterDeath(t, s, phase)
				check(t, s.Close())
			}
		})
	}
}

func verifyAfterDeath(t *testing.T, s *Store, phase string) {
	t.Helper()
	l, ok, err := s.Lease(ctx, "alice")
	check(t, err)
	engine := engineA
	switch phase {
	case "before install commit":
		if ok {
			t.Fatalf("uncommitted lease survived: %+v", l)
		}
		_, err := s.Install(ctx, grant(ttl), receipt)
		check(t, err)
	case "installed":
		if !ok || l.BootID != bootA {
			t.Fatalf("committed lease lost: %+v %v", l, ok)
		}
	case "engine bound":
		engine = engineB
		if _, err := s.EngineLeases(ctx, engineA, receipt); !errors.Is(err, ErrEngine) {
			t.Fatalf("replaced engine still served: %v", err)
		}
		_, err := s.Install(ctx, grant(ttl), receipt)
		check(t, err)
	case "before rebind commit":
		if !ok || l.BootID != bootA {
			t.Fatalf("uncommitted rebinding survived: %+v", l)
		}
		// Still no deadline without a usable clock after the reboot.
		e, err := s.EngineLeases(ctx, engineA, at(15*time.Minute, 30*time.Second, bootB, false))
		check(t, err)
		if len(e.NotAfterBoot) != 0 {
			t.Fatalf("deadline without a usable clock: %v", e.NotAfterBoot)
		}
	case "rebound":
		if !ok || l.BootID != bootB || l.NotAfterBoot != 30*time.Second+45*time.Minute {
			t.Fatalf("committed rebinding lost: %+v", l)
		}
	}
	// In every case the restarted process serves the same deadline, even
	// with the wall clock set back afterwards.
	now := rebootClock
	if phase == "before install commit" || phase == "installed" || phase == "engine bound" {
		now = at(15*time.Minute, 1000*time.Second+15*time.Minute, bootA, true)
	}
	e, err := s.EngineLeases(ctx, engine, now)
	check(t, err)
	want := now.Boot + 45*time.Minute
	if e.NotAfterBoot["alice"] != want {
		t.Fatalf("deadline after restart %v, want %v", e.NotAfterBoot, want)
	}
	now.Boot += time.Minute
	now.Wall = t0.Add(time.Minute)
	e, err = s.EngineLeases(ctx, engine, now)
	check(t, err)
	if e.NotAfterBoot["alice"] != want {
		t.Fatalf("deadline after a setback %v, want %v", e.NotAfterBoot, want)
	}
}
