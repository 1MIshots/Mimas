package accounting

import (
	"bufio"
	"bytes"
	"context"
	"database/sql"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"
)

func TestCollectionCrashChild(t *testing.T) {
	phase, dir := os.Getenv("MIMAS_COLLECTION_PHASE"), os.Getenv("MIMAS_COLLECTION_DIR")
	if phase == "" {
		return
	}
	s, err := Create(ctx, dir, identity, 8)
	check(t, err)
	r, err := s.StartRun(ctx, []string{right})
	check(t, err)
	first := begin(t, s, r)
	complete(t, s, first, map[string]Counters{right: {10, 20}})
	ready := func() {
		fmt.Println("ready")
		for {
			time.Sleep(time.Hour)
		}
	}
	if phase == "before begin commit" {
		s.commit = func(*sql.Tx) error { ready(); return nil }
	}
	second := begin(t, s, r)
	if phase == "after begin" {
		ready()
	}
	if phase == "before completion commit" {
		s.commit = func(*sql.Tx) error { ready(); return nil }
	}
	complete(t, s, second, map[string]Counters{right: {13, 25}})
	if phase == "after ack" {
		d := pending(t, s)
		check(t, s.Acknowledge(ctx, d, d.through))
	}
	ready()
}

func TestProcessDeathPreservesCollectionBoundariesAndMonotonicIDs(t *testing.T) {
	executable, err := os.Executable()
	check(t, err)
	for _, phase := range []string{"before begin commit", "after begin", "before completion commit", "after completion", "after ack"} {
		t.Run(phase, func(t *testing.T) {
			for range 2 {
				dir := filepath.Join(t.TempDir(), "state")
				timed, cancel := context.WithTimeout(ctx, 20*time.Second)
				cmd := exec.CommandContext(timed, executable, "-test.run=^TestCollectionCrashChild$", "-test.count=1")
				cmd.Env = append(os.Environ(), "MIMAS_COLLECTION_PHASE="+phase, "MIMAS_COLLECTION_DIR="+dir)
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
				s, err := Open(ctx, dir, identity)
				check(t, err)
				func() {
					defer s.Close()
					v := status(t, s)
					d := pending(t, s)
					wantID := int64(3)
					switch phase {
					case "before begin commit":
						wantID = 2 // reading 1 is kept but belongs to the dead process
						if d.Collected != nil || v.NextSeq != 1 || len(d.Batches) != 1 {
							t.Fatal(d, v)
						}
					case "after begin", "before completion commit":
						if d.Collected != nil || v.NextSeq != 1 {
							t.Fatal("uncommitted reading became fresh", d, v)
						}
					case "after completion":
						if v.NextSeq != 2 || len(d.Batches) != 2 || d.Batches[1].Up != 3 || d.Batches[1].Down != 5 {
							t.Fatal("committed reading lost", d, v)
						}
						if d.Collected != nil {
							t.Fatal("a reading of the dead process was delivered as fresh", d)
						}
					case "after ack":
						if d.Collected != nil || v.NextSeq != 2 || v.AckedSeq != 2 || len(d.Batches) != 0 {
							t.Fatal(d, v)
						}
					}
					next := begin(t, s, v.Run)
					complete(t, s, next, map[string]Counters{right: {13, 25}})
					d = pending(t, s)
					if d.Collected == nil || d.Collected.ID != wantID || d.Collected.Through != 2 {
						t.Fatal("reading identity reused or bytes duplicated", d)
					}
					if phase == "before begin commit" || phase == "after begin" || phase == "before completion commit" {
						if len(d.Batches) != 2 || d.Batches[1].Up != 3 || d.Batches[1].Down != 5 {
							t.Fatal(d)
						}
					}
					if phase == "after ack" && len(d.Batches) != 0 {
						t.Fatal("acknowledged bytes resurrected", d)
					}
				}()
			}
		})
	}
}
