package powerloss

import (
	"bufio"
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"testing"
	"time"

	"github.com/1mishots/mimas/agent/accounting"
	"github.com/1mishots/mimas/agent/journal"
	"github.com/1mishots/mimas/agent/lease"
)

const nodeID = "00000000-0000-4000-8000-000000000001"
const right = "00000000-0000-4000-8000-000000000002"
const bootA = "00000000-0000-4000-8000-000000000003"
const bootB = "00000000-0000-4000-8000-000000000004"

var (
	journalID    = journal.Identity{NodeID: nodeID, Epoch: 1}
	accountingID = accounting.Identity{NodeID: nodeID, Epoch: 1}
	leaseID      = lease.Identity{NodeID: nodeID, Epoch: 1}
	wall         = time.Date(2026, 12, 3, 0, 0, 0, 0, time.UTC)
)

type operation struct {
	name string
	run  func() error
}

type store interface{ Close() error }

func require(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

// TestPowerLossFixture is the test binary's entry point for the block-device
// harness. The workload pauses before the next write until its mark is logged.
func TestPowerLossFixture(t *testing.T) {
	mode := os.Getenv("MIMAS_POWER_FIXTURE")
	if mode == "" {
		t.Skip("run through agent/powerloss/run.py")
	}
	ctx := t.Context()
	root, kind := os.Getenv("MIMAS_POWER_DIR"), os.Getenv("MIMAS_POWER_KIND")
	if !filepath.IsAbs(root) {
		t.Fatal("need an absolute fixture directory")
	}

	if mode == "seed" {
		for _, k := range []string{"journal", "accounting", "lease"} {
			s, _, _ := fixture(t, ctx, root, k, true)
			require(t, s.Close())
		}
		return
	}
	s, path, ops := fixture(t, ctx, root, kind, false)
	defer func() { require(t, s.Close()) }()
	if mode == "verify" {
		hash := snapshot(t, ctx, path, true)
		fmt.Println("state", hash)
		return
	}
	if mode != "write" && mode != "fault" {
		t.Fatal("unknown fixture mode")
	}

	input := bufio.NewReader(os.Stdin)
	mark := func(name string) {
		fmt.Println("mark", name, snapshot(t, ctx, path, false))
		line, err := input.ReadString('\n')
		require(t, err)
		if line != "continue\n" {
			t.Fatal("unexpected reply from the block-device harness")
		}
	}
	mark("before")
	for _, op := range ops {
		err := op.run()
		if mode == "fault" {
			if err == nil {
				t.Fatalf("%s reported success with writes refused", op.name)
			}
			// The phase can only succeed on real SQLite IOERR, never a
			// validation error or a would-be grant returned alongside IOERR.
			var code interface{ Code() int }
			if !errors.As(err, &code) || code.Code()&255 != 10 {
				t.Fatalf("%s: expected SQLite IOERR, got %v", op.name, err)
			}
			fmt.Println("fault", op.name)
			line, err := input.ReadString('\n')
			require(t, err)
			if line != "continue\n" {
				t.Fatal("the fault target was not cleared")
			}
			return
		}
		require(t, err)
		mark(op.name)
	}
	checkpoint(t, ctx, path)
	mark("checkpoint")
	fmt.Println("cut")
	_, err := input.ReadString('\n')
	require(t, err)
	t.Fatal("the writer closed instead of being stopped")
}

func fixture(t *testing.T, ctx context.Context, root, kind string, create bool) (store, string, []operation) {
	t.Helper()
	dir := filepath.Join(root, kind)
	switch kind {
	case "journal":
		path := filepath.Join(dir, "commands.sqlite3")
		if create {
			s, err := journal.Create(ctx, dir, journalID)
			require(t, err)
			return s, path, nil
		}
		s, err := journal.Open(ctx, dir, journalID)
		require(t, err)
		return s, path, commandOperations(ctx, s)
	case "accounting":
		path := filepath.Join(dir, "usage.sqlite3")
		if create {
			s, err := accounting.Create(ctx, dir, accountingID, 8)
			require(t, err)
			return s, path, nil
		}
		s, err := accounting.Open(ctx, dir, accountingID)
		require(t, err)
		return s, path, accountingOperations(ctx, s)
	case "lease":
		path := filepath.Join(dir, "leases.sqlite3")
		if create {
			s, err := lease.Create(ctx, dir, leaseID, time.Hour)
			require(t, err)
			return s, path, nil
		}
		s, err := lease.Open(ctx, dir, leaseID, time.Hour)
		require(t, err)
		return s, path, leaseOperations(ctx, s)
	default:
		t.Fatalf("unknown journal %q", kind)
		return nil, "", nil
	}
}

func commandOperations(ctx context.Context, s *journal.Store) []operation {
	command := func(id string, seq int64) journal.Command {
		return journal.Command{
			Ref:  journal.Ref{ID: id, Seq: seq, Epoch: journalID.Epoch},
			Kind: "ping", PayloadHash: sha256.Sum256([]byte("{}")), Deadline: wall.Add(time.Hour),
		}
	}
	first, second := command("first", 1), command("second", 2)
	result := journal.Result{State: journal.Applied}
	var permit *journal.Permit
	return []operation{
		{"intent", func() error {
			r, err := s.Prepare(ctx, first)
			permit = r.Permit
			if (permit == nil) == (err == nil) {
				return errors.New("journal reported an inconsistent permit")
			}
			return err
		}},
		{"outcome", func() error { _, err := s.Complete(ctx, permit, result); return err }},
		{"confirmed", func() error { return s.Confirm(ctx, first.Ref, result) }},
		{"uncertain", func() error { _, err := s.Prepare(ctx, second); return err }},
		{"floor", func() error { return s.AdvanceFloor(ctx, journalID.Epoch, 3, []journal.Ref{second.Ref}) }},
		{"pruned", func() error {
			n, err := s.Prune(ctx)
			if err == nil && n != 1 {
				return errors.New("expected exactly one pruned command")
			}
			return err
		}},
	}
}

func accountingOperations(ctx context.Context, s *accounting.Store) []operation {
	var run accounting.Run
	var ticket *accounting.Reading
	return []operation{
		{"started", func() error {
			var err error
			run, err = s.StartRun(ctx, []string{right})
			if (run == (accounting.Run{})) == (err == nil) {
				return errors.New("accounting reported an inconsistent run")
			}
			return err
		}},
		{"counters", func() error { return s.Record(ctx, run, map[string]accounting.Counters{right: {Up: 10, Down: 20}}) }},
		{"read-start", func() error { var err error; ticket, err = s.BeginCollection(ctx, run); return err }},
		{"collected", func() error {
			return s.CompleteCollection(ctx, ticket, map[string]accounting.Counters{right: {Up: 15, Down: 25}})
		}},
		{"final", func() error { return s.Finalize(ctx, run, right, accounting.Counters{Up: 16, Down: 28}) }},
		{"acked", func() error {
			d, err := s.Pending(ctx, 8)
			if err != nil {
				return err
			}
			return s.Acknowledge(ctx, d, 1)
		}},
	}
}

func leaseOperations(ctx context.Context, s *lease.Store) []operation {
	initial := lease.Clock{Wall: wall, Boot: time.Minute, BootID: bootA, WallSynced: true}
	reboot := lease.Clock{Wall: wall.Add(15 * time.Minute), Boot: time.Second, BootID: bootB, WallSynced: true}
	grant := lease.Grant{User: "alice", Version: 1, TTL: time.Hour, Expires: wall.Add(time.Hour)}
	return []operation{
		{"bound", func() error { return s.BindEngine(ctx, "run-a") }},
		{"installed", func() error { _, err := s.Install(ctx, grant, initial); return err }},
		{"rebound", func() error {
			e, err := s.EngineLeases(ctx, "run-a", reboot)
			if err == nil && e.NotAfterBoot["alice"] != time.Second+45*time.Minute {
				return errors.New("wrong deadline after rebinding")
			}
			return err
		}},
		{"renewed", func() error {
			grant.Version++
			grant.Expires = reboot.Wall.Add(time.Hour)
			_, err := s.Install(ctx, grant, reboot)
			return err
		}},
		{"engine-changed", func() error { return s.BindEngine(ctx, "run-b") }},
	}
}

func checkpoint(t *testing.T, ctx context.Context, path string) {
	t.Helper()
	u := url.URL{Scheme: "file", Path: path, RawQuery: "mode=rw&_pragma=synchronous%28FULL%29"}
	db, err := sql.Open("sqlite", u.String())
	require(t, err)
	defer db.Close()
	var busy, written, checkpointed int
	require(t, db.QueryRowContext(ctx, "PRAGMA wal_checkpoint(TRUNCATE)").Scan(&busy, &written, &checkpointed))
	if busy != 0 || written != 0 || checkpointed != 0 {
		t.Fatalf("WAL truncate did not finish: %d %d %d", busy, written, checkpointed)
	}
	info, err := os.Stat(path + "-wal")
	require(t, err)
	if info.Size() != 0 {
		t.Fatal("WAL was not truncated")
	}
}

// snapshot hashes all rows of every application table and includes their
// names. A mark records the complete state, not just whether Open succeeded.
func snapshot(t *testing.T, ctx context.Context, path string, integrity bool) string {
	t.Helper()
	u := url.URL{Scheme: "file", Path: path, RawQuery: "mode=ro"}
	db, err := sql.Open("sqlite", u.String())
	require(t, err)
	defer db.Close()
	if integrity {
		var health string
		require(t, db.QueryRowContext(ctx, "PRAGMA integrity_check").Scan(&health))
		if health != "ok" {
			t.Fatalf("SQLite integrity check: %s", health)
		}
	}
	tables, err := db.QueryContext(ctx, "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")
	require(t, err)
	defer tables.Close()
	h := sha256.New()
	for tables.Next() {
		var name string
		require(t, tables.Scan(&name))
		fmt.Fprintln(h, name)
		for _, line := range readTable(t, ctx, db, name) {
			fmt.Fprintln(h, line)
		}
	}
	require(t, tables.Err())
	return hex.EncodeToString(h.Sum(nil))
}

func readTable(t *testing.T, ctx context.Context, db *sql.DB, table string) []string {
	t.Helper()
	rows, err := db.QueryContext(ctx, "SELECT * FROM \""+strings.ReplaceAll(table, "\"", "\"\"")+"\"")
	require(t, err)
	defer rows.Close()
	columns, err := rows.Columns()
	require(t, err)
	values, outs := make([]any, len(columns)), make([]any, len(columns))
	for i := range values {
		outs[i] = &values[i]
	}
	var lines []string
	for rows.Next() {
		require(t, rows.Scan(outs...))
		line, err := json.Marshal(values)
		require(t, err)
		lines = append(lines, string(line))
	}
	require(t, rows.Err())
	sort.Strings(lines)
	return lines
}
