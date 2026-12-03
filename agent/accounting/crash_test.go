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

func TestAccountingCrashChild(t *testing.T) {
	phase, dir := os.Getenv("MIMAS_ACCOUNTING_PHASE"), os.Getenv("MIMAS_ACCOUNTING_DIR")
	if phase == "" {
		return
	}
	s, err := Create(ctx, dir, identity, 8)
	check(t, err)
	r, err := s.StartRun(ctx, []string{right})
	check(t, err)
	ready := func() {
		fmt.Println("ready")
		for {
			time.Sleep(time.Hour)
		}
	}
	if phase == "before reading commit" {
		s.commit = func(*sql.Tx) error { ready(); return nil }
	}
	record(t, s, r, map[string]Counters{right: {10, 20}})
	switch phase {
	case "reading", "before reading commit":
	case "final":
		check(t, s.Finalize(ctx, r, right, Counters{12, 23}))
	case "ack":
		d := pending(t, s)
		check(t, s.Acknowledge(ctx, d, 1))
	case "restart":
		_, err = s.StartRun(ctx, []string{right})
		check(t, err)
	default:
		t.Fatal(phase)
	}
	ready()
}

func TestProcessDeathPreservesAccountingAndAck(t *testing.T) {
	executable, err := os.Executable()
	check(t, err)
	for _, phase := range []string{"before reading commit", "reading", "final", "ack", "restart"} {
		t.Run(phase, func(t *testing.T) {
			for range 2 {
				dir := filepath.Join(t.TempDir(), "state")
				timed, cancel := context.WithTimeout(ctx, 20*time.Second)
				cmd := exec.CommandContext(timed, executable, "-test.run=^TestAccountingCrashChild$", "-test.count=1")
				cmd.Env = append(os.Environ(), "MIMAS_ACCOUNTING_PHASE="+phase, "MIMAS_ACCOUNTING_DIR="+dir)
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
					switch phase {
					case "before reading commit":
						if v.NextSeq != 0 || len(d.Batches) != 0 {
							t.Fatal(v, d)
						}
						record(t, s, v.Run, map[string]Counters{right: {10, 20}})
					case "reading":
						if len(d.Batches) != 1 || d.Batches[0].Up != 10 {
							t.Fatal(d)
						}
						record(t, s, v.Run, map[string]Counters{right: {10, 20}})
					case "final":
						if len(d.Batches) != 2 || d.Batches[1].Kind != "final" || d.Batches[1].Up != 2 {
							t.Fatal(d)
						}
						record(t, s, v.Run, map[string]Counters{})
					case "ack":
						if len(d.Batches) != 0 || v.AckedSeq != 1 {
							t.Fatal(d, v)
						}
						record(t, s, v.Run, map[string]Counters{right: {11, 21}})
					case "restart":
						if v.Run.CounterEpoch != 2 || len(d.Batches) != 2 || d.Batches[1].Kind != "lost" {
							t.Fatal(d, v)
						}
						record(t, s, v.Run, map[string]Counters{right: {1, 1}})
					}
					d = pending(t, s)
					switch phase {
					case "before reading commit", "reading":
						if len(d.Batches) != 1 || d.Batches[0].Up != 10 {
							t.Fatal(d)
						}
					case "ack":
						if len(d.Batches) != 1 || d.Batches[0].Seq != 2 || d.Batches[0].Up != 1 {
							t.Fatal(d)
						}
					}
				}()
			}
		})
	}
}
