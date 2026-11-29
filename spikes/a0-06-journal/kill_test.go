package journal

import (
	"math/rand"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"
)

const helperEnv = "MIMAS_JOURNAL_KILL_HELPER"

// TestKillHelperWriter is the child process of the kill test; it is skipped
// in normal runs. It collects forever, acknowledging every third batch. The
// engine counter of the same instance keeps the bytes across Agent crashes.
func TestKillHelperWriter(t *testing.T) {
	path := os.Getenv(helperEnv)
	if path == "" {
		t.Skip("child process of TestProcessKillNeverTearsDurableState")
	}
	j, err := Open(FileStore{Path: path})
	if err != nil {
		os.Exit(3)
	}
	counter := j.LastSeen()["alice"].Up
	for {
		counter += 1000
		if _, err := j.Collect(Reading{Instance: "i1", Users: map[string]Counters{"alice": {Up: counter}}}); err != nil {
			os.Exit(4)
		}
		if seq := j.NextSeq() - 1; seq%3 == 0 {
			if err := j.Ack(seq); err != nil {
				os.Exit(5)
			}
		}
	}
}

func TestProcessKillNeverTearsDurableState(t *testing.T) {
	if testing.Short() {
		t.Skip("spawns child processes")
	}
	path := filepath.Join(t.TempDir(), "journal.json")
	store := FileStore{Path: path}
	if err := Init(store, "node-a"); err != nil {
		t.Fatal(err)
	}
	j, err := Open(store)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := j.StartInstance("i1", []string{"alice"}); err != nil {
		t.Fatal(err)
	}
	rng := rand.New(rand.NewSource(1))
	var previous uint64
	progressed := 0
	for i := 0; i < 25; i++ {
		child := exec.Command(os.Args[0], "-test.run=^TestKillHelperWriter$")
		child.Env = append(os.Environ(), helperEnv+"="+path)
		if err := child.Start(); err != nil {
			t.Fatal(err)
		}
		time.Sleep(time.Duration(20+rng.Intn(80)) * time.Millisecond)
		if err := child.Process.Kill(); err != nil {
			t.Fatal(err)
		}
		_ = child.Wait()
		if code := child.ProcessState.ExitCode(); code >= 3 && code <= 5 {
			t.Fatalf("writer failed by itself (code %d) before the kill", code)
		}
		j, err := Open(store)
		if err != nil {
			t.Fatalf("kill %d left unreadable state: %v", i, err)
		}
		seen := j.LastSeen()["alice"].Up
		if seen < previous || seen != 1000*(j.NextSeq()-1) {
			t.Fatalf("kill %d: last-seen %d, previous %d, next seq %d", i, seen, previous, j.NextSeq())
		}
		for _, b := range j.Pending() {
			if b.CumUp > seen || b.Seq >= j.NextSeq() {
				t.Fatalf("kill %d: pending batch ahead of durable state: %+v", i, b)
			}
		}
		if seen > previous {
			progressed++
		}
		previous = seen
	}
	leftovers, _ := filepath.Glob(filepath.Join(filepath.Dir(path), ".journal-*.tmp"))
	t.Logf("25 kills, %d with progress, last-seen %d bytes, %d leftover temp files", progressed, previous, len(leftovers))
	if progressed < 20 {
		t.Fatalf("kills did not interrupt active writing: %d/25 progressed", progressed)
	}
}
