package journal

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
	"runtime"
	"testing"
	"time"
)

// TestJournalCrashChild is run only by the subprocess test below. It never
// exits gracefully once ready; the parent must terminate the real process.
func TestJournalCrashChild(t *testing.T) {
	phase, dir := os.Getenv("MIMAS_JOURNAL_CHILD_PHASE"), os.Getenv("MIMAS_JOURNAL_CHILD_DIR")
	if phase == "" {
		return
	}
	ctx := context.Background()
	s, err := Create(ctx, dir, testIdentity)
	if err != nil {
		t.Fatal(err)
	}
	ready := func() {
		fmt.Println("ready")
		for {
			time.Sleep(time.Hour)
		}
	}
	if phase == "before commit" {
		s.commit = func(_ *sql.Tx) error { ready(); return nil }
	}
	c := testCommand(1)
	if phase == "floor" {
		c = testCommand(3)
	}
	r := mustPrepare(t, s, c)
	if r.Permit == nil {
		t.Fatal("fresh command did not get a permit")
	}
	if phase == "intent" {
		ready()
	}
	if phase == "waiting" {
		known := mustComplete(t, s, mustPrepare(t, s, testCommand(2)))
		if err := s.AdvanceFloor(ctx, 1, 4, []Ref{r.Ref, known.Ref}); err != nil {
			t.Fatal(err)
		}
		ready()
	}
	file, err := os.OpenFile(filepath.Join(dir, "effect"), os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := file.WriteString("once\n"); err != nil {
		t.Fatal(err)
	}
	if err := file.Sync(); err != nil {
		t.Fatal(err)
	}
	if err := file.Close(); err != nil {
		t.Fatal(err)
	}
	if phase == "effect" {
		ready()
	}
	e := mustComplete(t, s, r)
	if phase == "result" {
		ready()
	}
	if phase == "floor" {
		if err := s.AdvanceFloor(ctx, 1, 4, nil); err != nil {
			t.Fatal(err)
		}
	} else if err := s.Confirm(ctx, e.Ref, e.Result); err != nil {
		t.Fatal(err)
	}
	if phase == "confirmed" {
		ready()
	}
	if _, err := s.Prune(ctx); err != nil {
		t.Fatal(err)
	}
	ready()
}

func TestProcessDeathPreservesIntentResultsAndReplayBarrier(t *testing.T) {
	executable, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	for _, phase := range []string{"before commit", "intent", "effect", "result", "confirmed", "pruned", "floor", "waiting"} {
		t.Run(phase, func(t *testing.T) {
			for round := range 3 {
				dir := filepath.Join(t.TempDir(), "state")
				ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
				cmd := exec.CommandContext(ctx, executable, "-test.run=^TestJournalCrashChild$", "-test.count=1")
				cmd.Env = append(os.Environ(), "MIMAS_JOURNAL_CHILD_PHASE="+phase, "MIMAS_JOURNAL_CHILD_DIR="+dir)
				var stderr bytes.Buffer
				cmd.Stderr = &stderr
				stdout, err := cmd.StdoutPipe()
				if err != nil {
					cancel()
					t.Fatal(err)
				}
				if err := cmd.Start(); err != nil {
					cancel()
					t.Fatal(err)
				}
				line, readErr := bufio.NewReader(stdout).ReadString('\n')
				if readErr != nil || line != "ready\n" {
					_ = cmd.Process.Kill()
					_ = cmd.Wait()
					cancel()
					t.Fatalf("child %s: %q %v %s", phase, line, readErr, stderr.String())
				}
				if err := cmd.Process.Kill(); err != nil {
					cancel()
					t.Fatal(err)
				}
				waitErr := cmd.Wait()
				cancel()
				if waitErr == nil {
					t.Fatal("child exited without a crash")
				}
				t.Logf("%s round %d: forced process death (%s)", phase, round+1, runtime.GOOS)
				s, err := Open(context.Background(), dir, testIdentity)
				if err != nil {
					t.Fatal(err)
				}
				func() {
					defer s.Close()
					c := testCommand(1)
					// Use the child's stored deadline for matching a redelivery.
					if e, err := load(context.Background(), s.db, 1, 1); err == nil {
						c = e.Command
					}
					r, err := s.Prepare(context.Background(), c)
					switch phase {
					case "before commit":
						if err != nil || r.Permit == nil {
							t.Fatalf("uncommitted intent survived: %+v %v", r, err)
						}
					case "intent", "effect", "waiting":
						if err != nil || r.Permit != nil || r.State != NeedsCheck {
							t.Fatalf("uncertain intent repeated or guessed: %+v %v", r, err)
						}
					case "result", "confirmed":
						if err != nil || r.Permit != nil || r.State != Applied {
							t.Fatalf("saved result lost: %+v %v", r, err)
						}
					case "pruned", "floor":
						if !errors.Is(err, ErrReplay) {
							t.Fatalf("replay barrier lost: %v", err)
						}
					}
					if phase == "effect" || phase == "result" || phase == "confirmed" || phase == "pruned" || phase == "floor" {
						data, err := os.ReadFile(filepath.Join(dir, "effect"))
						if err != nil || string(data) != "once\n" {
							t.Fatalf("external effect count changed: %q %v", data, err)
						}
					}
					if phase == "waiting" {
						e, err := load(context.Background(), s.db, 1, 2)
						if err != nil {
							t.Fatal(err)
						}
						results, err := s.Reconcile(context.Background(), 1, []Ref{r.Ref, e.Ref})
						if err != nil || len(results) != 1 || results[0].Seq != 2 {
							t.Fatalf("cannot distinguish known and uncertain outcomes after crash: %+v %v", results, err)
						}
						if n, err := s.Prune(context.Background()); err != nil || n != 0 {
							t.Fatal("pruned a result still needed by panel")
						}
					}
				}()
			}
		})
	}
}
