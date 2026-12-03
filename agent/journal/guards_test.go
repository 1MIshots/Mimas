package journal

import (
	"context"
	"database/sql"
	"errors"
	"math"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"sync"
	"testing"
	"time"

	"modernc.org/sqlite"
)

func testStore(t *testing.T) (*Store, string) {
	t.Helper()
	dir := filepath.Join(t.TempDir(), "state ? # данные")
	s, err := Create(context.Background(), dir, testIdentity)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = s.Close() })
	return s, dir
}

func mustPrepare(t *testing.T, s *Store, c Command) Receipt {
	t.Helper()
	r, err := s.Prepare(context.Background(), c)
	if err != nil {
		t.Fatal(err)
	}
	return r
}

func mustComplete(t *testing.T, s *Store, r Receipt) Entry {
	t.Helper()
	e, err := s.Complete(context.Background(), r.Permit, Result{State: Applied})
	if err != nil {
		t.Fatal(err)
	}
	return e
}

func statsOf(t *testing.T, s *Store) Stats {
	t.Helper()
	v, err := s.Stats(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	return v
}

func TestMissingCorruptOrDifferentStateNeverInitializesItself(t *testing.T) {
	ctx := context.Background()
	s, dir := testStore(t)
	if _, err := Create(ctx, dir, testIdentity); err == nil {
		t.Fatal("reset existing state")
	}
	if _, err := Open(ctx, filepath.Join(t.TempDir(), "missing"), testIdentity); err == nil {
		t.Fatal("opened missing state")
	}
	for _, id := range []Identity{{NodeID: testIdentity.NodeID, Epoch: 2}, {NodeID: "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", Epoch: 1}} {
		if other, err := Open(ctx, dir, id); err == nil {
			other.Close()
			t.Fatal("opened state for a different identity")
		}
	}
	if err := s.Close(); err != nil {
		t.Fatal(err)
	}
	if err := os.Remove(filepath.Join(dir, databaseName)); err != nil {
		t.Fatal(err)
	}
	if _, err := Open(ctx, dir, testIdentity); err == nil {
		t.Fatal("recreated missing database")
	}
	if err := os.WriteFile(filepath.Join(dir, databaseName), []byte("not a database"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := Open(ctx, dir, testIdentity); err == nil {
		t.Fatal("replaced corrupt database")
	}
	data, err := os.ReadFile(filepath.Join(dir, databaseName))
	if err != nil || string(data) != "not a database" {
		t.Fatal("corrupt state was overwritten")
	}
}

func TestUnknownSchemaAndUnsafePathsAreRefused(t *testing.T) {
	ctx := context.Background()
	for _, pragma := range []string{"user_version=2", "application_id=0"} {
		s, dir := testStore(t)
		if _, err := s.db.ExecContext(ctx, "PRAGMA "+pragma); err != nil {
			t.Fatal(err)
		}
		s.Close()
		if _, err := Open(ctx, dir, testIdentity); err == nil {
			t.Fatal("opened unknown schema")
		}
	}
	if runtime.GOOS == "windows" {
		return
	}
	for _, target := range []string{"directory", "database", "-wal", "-shm"} {
		t.Run(target, func(t *testing.T) {
			s, dir := testStore(t)
			s.Close()
			path := dir
			if target != "directory" {
				path = filepath.Join(dir, databaseName)
				if target != "database" {
					path += target
				}
			}
			if target == "directory" || target == "database" {
				if err := os.Chmod(path, 0o755); err != nil {
					t.Fatal(err)
				}
				if _, err := Open(ctx, dir, testIdentity); err == nil {
					t.Fatal("opened non-private state")
				}
				if err := os.Chmod(path, 0o700); err != nil {
					t.Fatal(err)
				}
			}
			if target == "directory" {
				link := filepath.Join(t.TempDir(), "linked-state")
				if err := os.Symlink(dir, link); err != nil {
					t.Fatal(err)
				}
				if _, err := Open(ctx, link, testIdentity); err == nil {
					t.Fatal("followed directory symlink")
				}
			} else {
				if err := os.Remove(path); err != nil && !os.IsNotExist(err) {
					t.Fatal(err)
				}
				if err := os.Symlink(filepath.Join(t.TempDir(), "target"), path); err != nil {
					t.Fatal(err)
				}
				if _, err := Open(ctx, dir, testIdentity); err == nil {
					t.Fatal("followed journal symlink")
				}
			}
		})
	}
}

func TestResultsAreImmutableAndPermitsCannotSurviveReopen(t *testing.T) {
	ctx := context.Background()
	s, dir := testStore(t)
	c := testCommand(1)
	r := mustPrepare(t, s, c)
	e := mustComplete(t, s, r)
	if _, err := s.Complete(ctx, r.Permit, e.Result); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Complete(ctx, r.Permit, Result{State: Failed}); !errors.Is(err, ErrConflict) {
		t.Fatalf("changed final result: %v", err)
	}
	if err := s.Confirm(ctx, c.Ref, Result{State: Failed}); !errors.Is(err, ErrConflict) {
		t.Fatalf("confirmed wrong result: %v", err)
	}
	if n, err := s.Prune(ctx); err != nil || n != 0 {
		t.Fatal("removed unconfirmed result")
	}
	s.Close()
	next, err := Open(ctx, dir, testIdentity)
	if err != nil {
		t.Fatal(err)
	}
	defer next.Close()
	if _, err := next.Complete(ctx, r.Permit, e.Result); !errors.Is(err, ErrInvalid) {
		t.Fatal("old process permit accepted")
	}
	if _, err := next.Complete(ctx, nil, e.Result); !errors.Is(err, ErrInvalid) {
		t.Fatal("nil permit accepted")
	}
	replay := mustPrepare(t, next, c)
	if replay.Permit != nil || replay.Result != e.Result {
		t.Fatalf("lost ACK did not reproduce the saved result: %+v", replay)
	}
	results, err := next.Reconcile(ctx, 1, []Ref{c.Ref})
	if err != nil || len(results) != 1 || results[0].Result != e.Result {
		t.Fatalf("reconcile: %+v %v", results, err)
	}
}

func TestHighWaterNeverJumpsOverAnUnknownOrMissingResult(t *testing.T) {
	ctx := context.Background()
	s, _ := testStore(t)
	second := mustComplete(t, s, mustPrepare(t, s, testCommand(2)))
	if err := s.Confirm(ctx, second.Ref, second.Result); err != nil {
		t.Fatal(err)
	}
	if statsOf(t, s).HighWater != 0 {
		t.Fatal("jumped over missing seq 1")
	}
	if n, err := s.Prune(ctx); err != nil || n != 0 {
		t.Fatal("removed a result above the mark")
	}
	first := mustPrepare(t, s, testCommand(1))
	if statsOf(t, s).HighWater != 0 {
		t.Fatal("jumped over uncertain seq 1")
	}
	mustComplete(t, s, mustPrepare(t, s, testCommand(3)))
	if statsOf(t, s).HighWater != 0 {
		t.Fatal("finishing seq 3 jumped over uncertain seq 1")
	}
	mustComplete(t, s, first)
	if statsOf(t, s).HighWater != 3 {
		t.Fatal("did not advance over contiguous known outcomes")
	}
	if n, err := s.Prune(ctx); err != nil || n != 1 {
		t.Fatalf("confirmed seq 2 must be removable: %d %v", n, err)
	}
	if err := s.AdvanceFloor(ctx, 1, 2, nil); err != nil {
		t.Fatal(err)
	}
	if statsOf(t, s).HighWater != 3 {
		t.Fatal("a lower panel floor lowered a completed high-water mark")
	}
}

func TestFloorRetainsNeedsCheckResultsAndNeverInventsAnOutcome(t *testing.T) {
	ctx := context.Background()
	s, _ := testStore(t)
	unknown := mustPrepare(t, s, testCommand(1))
	known := mustComplete(t, s, mustPrepare(t, s, testCommand(2)))
	if err := s.Confirm(ctx, known.Ref, known.Result); err != nil {
		t.Fatal(err)
	}
	refs := []Ref{unknown.Ref, known.Ref}
	if err := s.AdvanceFloor(ctx, 1, 4, refs); err != nil {
		t.Fatal(err)
	}
	if n, err := s.Prune(ctx); err != nil || n != 0 {
		t.Fatal("removed a command the panel needs to reconcile")
	}
	results, err := s.Reconcile(ctx, 1, append(refs, Ref{ID: "missing", Seq: 9, Epoch: 1}))
	if err != nil || len(results) != 1 || results[0].Ref != known.Ref {
		t.Fatalf("invented an outcome or lost the known one: %+v %v", results, err)
	}
	if err := s.AdvanceFloor(ctx, 1, 5, []Ref{unknown.Ref}); err != nil {
		t.Fatal(err)
	}
	if n, err := s.Prune(ctx); err != nil || n != 1 {
		t.Fatalf("did not clean the settled result: %d %v", n, err)
	}
	if err := s.AdvanceFloor(ctx, 1, 3, nil); err != nil {
		t.Fatal(err)
	}
	if n, err := s.Prune(ctx); err != nil || n != 0 {
		t.Fatal("stale floor removed a retained uncertain outcome")
	}
	if statsOf(t, s).HighWater != 4 || statsOf(t, s).Floor != 5 {
		t.Fatal("stale floor lowered the durable barrier")
	}
	if err := s.AdvanceFloor(ctx, 1, 5, nil); err != nil {
		t.Fatal(err)
	}
	if n, err := s.Prune(ctx); err != nil || n != 1 {
		t.Fatal("settlement by the panel's complete list did not free the old intent")
	}
	if _, err := s.Prepare(ctx, unknown.Command); !errors.Is(err, ErrReplay) {
		t.Fatal("old command admitted after floor cleanup")
	}
}

func TestEveryMutationChecksTheEpochAndConflictingInputsAreAtomic(t *testing.T) {
	ctx := context.Background()
	s, _ := testStore(t)
	c := testCommand(1)
	r := mustPrepare(t, s, c)
	old := c
	old.Epoch = 2
	if _, err := s.Prepare(ctx, old); !errors.Is(err, ErrIdentity) {
		t.Fatal("wrong epoch prepared")
	}
	if err := s.AdvanceFloor(ctx, 2, 99, nil); !errors.Is(err, ErrIdentity) {
		t.Fatal("wrong epoch advanced floor")
	}
	if err := s.Confirm(ctx, old.Ref, Result{State: Applied}); !errors.Is(err, ErrIdentity) {
		t.Fatal("wrong epoch confirmed")
	}
	if _, err := s.Reconcile(ctx, 2, []Ref{old.Ref}); !errors.Is(err, ErrIdentity) {
		t.Fatal("wrong epoch reconciled")
	}
	for name, edit := range map[string]func(*Command){
		"id": func(c *Command) { c.ID = "other" }, "kind": func(c *Command) { c.Kind = "other" },
		"hash": func(c *Command) { c.PayloadHash[0] ^= 1 }, "deadline": func(c *Command) { c.Deadline = c.Deadline.Add(time.Second) },
	} {
		t.Run(name, func(t *testing.T) {
			changed := c
			edit(&changed)
			if _, err := s.Prepare(ctx, changed); !errors.Is(err, ErrConflict) {
				t.Fatalf("conflicting command accepted: %v", err)
			}
		})
	}
	other := testCommand(2)
	other.ID = c.ID
	if _, err := s.Prepare(ctx, other); !errors.Is(err, ErrConflict) {
		t.Fatal("reused a retained command ID")
	}
	before := statsOf(t, s)
	if err := s.AdvanceFloor(ctx, 1, 99, []Ref{{ID: "different", Seq: 1, Epoch: 1}}); !errors.Is(err, ErrConflict) {
		t.Fatal("conflicting floor list accepted")
	}
	if statsOf(t, s) != before {
		t.Fatal("partial floor write committed")
	}
	if _, err := s.Complete(ctx, r.Permit, Result{State: NeedsCheck}); !errors.Is(err, ErrInvalid) {
		t.Fatal("uncertain outcome claimed as complete")
	}
}

func TestConcurrentConnectionsGrantOnlyOneAttempt(t *testing.T) {
	ctx := context.Background()
	a, dir := testStore(t)
	b, err := Open(ctx, dir, testIdentity)
	if err != nil {
		t.Fatal(err)
	}
	defer b.Close()
	c := testCommand(1)
	start := make(chan struct{})
	results := make(chan Receipt, 24)
	failures := make(chan error, 24)
	var wg sync.WaitGroup
	for i := range 24 {
		s := a
		if i%2 == 1 {
			s = b
		}
		wg.Go(func() { <-start; r, err := s.Prepare(ctx, c); results <- r; failures <- err })
	}
	close(start)
	wg.Wait()
	n := 0
	for range 24 {
		if err := <-failures; err != nil {
			t.Fatal(err)
		}
		if (<-results).Permit != nil {
			n++
		}
	}
	if n != 1 || statsOf(t, a).Entries != 1 {
		t.Fatalf("permits=%d stats=%+v", n, statsOf(t, a))
	}
}

func TestPrepareStartsWithTheDatabaseWriteLock(t *testing.T) {
	ctx := context.Background()
	s, dir := testStore(t)
	probe, err := Open(ctx, dir, testIdentity)
	if err != nil {
		t.Fatal(err)
	}
	defer probe.Close()
	if _, err := probe.db.ExecContext(ctx, `PRAGMA busy_timeout=0`); err != nil {
		t.Fatal(err)
	}
	c := testCommand(1)
	s.afterBegin = func() {
		tx, err := probe.db.BeginTx(ctx, nil)
		if err == nil {
			tx.Rollback()
			t.Error("transaction work started before acquiring the journal write lock")
		} else {
			var busy *sqlite.Error
			if !errors.As(err, &busy) || busy.Code()&255 != 5 {
				t.Fatalf("probe did not observe SQLITE_BUSY: %v", err)
			}
		}
	}
	r := mustPrepare(t, s, c)
	if r.Permit == nil || r.State != NeedsCheck || statsOf(t, s).HighWater != 0 {
		t.Fatalf("new intent: %+v", r)
	}
}

func TestWriteFailureAndAmbiguousCommitNeverGrantAPermit(t *testing.T) {
	ctx := context.Background()
	s, _ := testStore(t)
	if _, err := s.db.ExecContext(ctx, `CREATE TRIGGER reject_intent AFTER INSERT ON commands BEGIN SELECT RAISE(ABORT,'test failure'); END`); err != nil {
		t.Fatal(err)
	}
	c := testCommand(1)
	if r, err := s.Prepare(ctx, c); err == nil || r.Permit != nil {
		t.Fatal("write failure granted an attempt")
	}
	if statsOf(t, s).Entries != 0 {
		t.Fatal("part of failed transaction survived")
	}
	if _, err := s.db.ExecContext(ctx, `DROP TRIGGER reject_intent`); err != nil {
		t.Fatal(err)
	}
	s.commit = func(tx *sql.Tx) error {
		if err := tx.Commit(); err != nil {
			return err
		}
		return errors.New("lost commit response")
	}
	if r, err := s.Prepare(ctx, c); err == nil || r.Permit != nil {
		t.Fatal("ambiguous commit granted an attempt")
	}
	s.commit = (*sql.Tx).Commit
	if r := mustPrepare(t, s, c); r.Permit != nil || r.State != NeedsCheck {
		t.Fatal("ambiguous durable intent was repeated")
	}
}

func TestJournalLimitAndPhysicalFullNeverDropAnIntent(t *testing.T) {
	ctx := context.Background()
	t.Run("entries", func(t *testing.T) {
		s, _ := testStore(t)
		for i := int64(1); i <= MaxEntries; i++ {
			mustPrepare(t, s, testCommand(i))
		}
		if r, err := s.Prepare(ctx, testCommand(MaxEntries+1)); !errors.Is(err, ErrFull) || r.Permit != nil {
			t.Fatal("unbounded journal")
		}
		if statsOf(t, s).Entries != MaxEntries {
			t.Fatal("dropped an old intent to make room")
		}
	})
	t.Run("sqlite full", func(t *testing.T) {
		s, _ := testStore(t)
		var pages int
		if err := s.db.QueryRowContext(ctx, `PRAGMA page_count`).Scan(&pages); err != nil {
			t.Fatal(err)
		}
		if _, err := s.db.ExecContext(ctx, "PRAGMA max_page_count="+strconv.Itoa(pages)); err != nil {
			t.Fatal(err)
		}
		full := false
		for i := int64(1); i <= MaxEntries; i++ {
			r, err := s.Prepare(ctx, testCommand(i))
			if err != nil {
				var sqlFull *sqlite.Error
				if !errors.As(err, &sqlFull) || sqlFull.Code()&255 != 13 {
					t.Fatalf("did not hit SQLITE_FULL: %v", err)
				}
				if r.Permit != nil {
					t.Fatal("full database granted execution")
				}
				full = true
				break
			}
		}
		if !full {
			t.Fatal("physical database limit was not exercised")
		}
		if statsOf(t, s).Entries == 0 {
			t.Fatal("disk-full scenario did not retain earlier intents")
		}
	})
}

func TestSequenceExhaustionDoesNotWrapTheHighWaterMark(t *testing.T) {
	s, _ := testStore(t)
	if err := s.AdvanceFloor(context.Background(), 1, math.MaxInt64, nil); err != nil {
		t.Fatal(err)
	}
	mustComplete(t, s, mustPrepare(t, s, testCommand(math.MaxInt64)))
	if statsOf(t, s).HighWater != math.MaxInt64 {
		t.Fatal("sequence overflow")
	}
}

func TestDurabilityProfileAppliesToReplacementConnections(t *testing.T) {
	ctx := context.Background()
	s, _ := testStore(t)
	if s.db.Stats().MaxOpenConnections != 1 {
		t.Fatal("unbounded SQLite connection pool")
	}
	// Close physical connections between queries; DSN settings must apply
	// again, rather than only to the initial connection.
	s.db.SetMaxIdleConns(0)
	for round := range 3 {
		var mode string
		var synchronous int
		if err := s.db.QueryRowContext(ctx, `PRAGMA journal_mode`).Scan(&mode); err != nil {
			t.Fatal(err)
		}
		if err := s.db.QueryRowContext(ctx, `PRAGMA synchronous`).Scan(&synchronous); err != nil {
			t.Fatal(err)
		}
		if mode != "wal" || synchronous != 2 {
			t.Fatalf("connection %d lost WAL/FULL: %s %d", round, mode, synchronous)
		}
	}
}

func TestInvalidInputNeverChangesState(t *testing.T) {
	ctx := context.Background()
	s, _ := testStore(t)
	for _, edit := range []func(*Command){
		func(c *Command) { c.ID = "bad\nid" }, func(c *Command) { c.Seq = 0 }, func(c *Command) { c.Kind = "bad\nkind" },
		func(c *Command) { c.Deadline = time.Time{} }, func(c *Command) { c.Deadline = time.Date(2300, 1, 1, 0, 0, 0, 0, time.UTC) },
		func(c *Command) { c.Deadline = time.Date(2600, 1, 1, 0, 0, 0, 0, time.UTC) },
	} {
		c := testCommand(1)
		edit(&c)
		if _, err := s.Prepare(ctx, c); err == nil {
			t.Fatal("accepted invalid command")
		}
	}
	if statsOf(t, s).Entries != 0 {
		t.Fatal("invalid input created an intent")
	}
	r := mustPrepare(t, s, testCommand(1))
	for _, result := range []Result{{State: "unknown"}, {State: Applied, Reason: string([]byte{0xff})}, {State: Failed, Reason: string(make([]byte, 513))}} {
		if _, err := s.Complete(ctx, r.Permit, result); !errors.Is(err, ErrInvalid) {
			t.Fatal("invalid outcome accepted")
		}
	}
	for _, refs := range [][]Ref{{r.Ref, r.Ref}, {{ID: "x", Seq: 0, Epoch: 1}}, {{ID: "x", Seq: 9, Epoch: 2}}, make([]Ref, MaxEntries+1)} {
		if err := s.AdvanceFloor(ctx, 1, 9, refs); !errors.Is(err, ErrInvalid) {
			t.Fatal("invalid floor accepted")
		}
		if _, err := s.Reconcile(ctx, 1, refs); !errors.Is(err, ErrInvalid) {
			t.Fatal("invalid reconciliation accepted")
		}
	}
	if err := s.AdvanceFloor(ctx, 1, 0, nil); !errors.Is(err, ErrInvalid) {
		t.Fatal("zero floor accepted")
	}
	if statsOf(t, s).HighWater != 0 {
		t.Fatal("invalid input moved the high-water mark")
	}
}

func TestFailedCompletionCannotBecomeAReconcilableResult(t *testing.T) {
	ctx := context.Background()
	s, _ := testStore(t)
	r := mustPrepare(t, s, testCommand(1))
	if _, err := s.db.ExecContext(ctx, `CREATE TRIGGER reject_metadata BEFORE UPDATE ON metadata BEGIN SELECT RAISE(ABORT,'test failure'); END`); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Complete(ctx, r.Permit, Result{State: Applied}); err == nil {
		t.Fatal("completion ignored write failure")
	}
	results, err := s.Reconcile(ctx, 1, []Ref{r.Ref})
	if err != nil || len(results) != 0 {
		t.Fatal("uncommitted outcome used for reconciliation")
	}
	if statsOf(t, s).HighWater != 0 {
		t.Fatal("failed completion advanced mark")
	}
	if _, err := s.db.ExecContext(ctx, `DROP TRIGGER reject_metadata`); err != nil {
		t.Fatal(err)
	}
	mustComplete(t, s, r)
}

func TestIntentDoesNotClaimAnOutcomeFromWallClockTime(t *testing.T) {
	s, _ := testStore(t)
	c := testCommand(1)
	c.Deadline = time.Now().Add(-time.Hour)
	r := mustPrepare(t, s, c)
	if r.Permit == nil || r.State != NeedsCheck {
		t.Fatal("storage guessed a final outcome from wall-clock time")
	}
	// The executor can prove it refused to execute using its boot-clock
	// deadline checks, and only then record failed/expired explicitly.
	e, err := s.Complete(context.Background(), r.Permit, Result{State: Failed, Reason: "expired"})
	if err != nil || e.State != Failed {
		t.Fatalf("explicit expiry result: %+v %v", e, err)
	}
}

func TestInvalidIdentitiesCannotCreateState(t *testing.T) {
	for _, id := range []Identity{{NodeID: "bad", Epoch: 1}, {NodeID: testIdentity.NodeID, Epoch: 0}} {
		dir := filepath.Join(t.TempDir(), "state")
		if _, err := Create(context.Background(), dir, id); !errors.Is(err, ErrInvalid) {
			t.Fatalf("invalid identity accepted: %v", err)
		}
		if _, err := os.Stat(dir); !os.IsNotExist(err) {
			t.Fatal("invalid identity touched the state directory")
		}
	}
}

func TestASettledIntentCannotBeCompletedAndWrongReferencesCannotBeConfirmed(t *testing.T) {
	ctx := context.Background()
	s, _ := testStore(t)
	r := mustPrepare(t, s, testCommand(1))
	if err := s.AdvanceFloor(ctx, 1, 2, nil); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Complete(ctx, r.Permit, Result{State: Applied}); !errors.Is(err, ErrConflict) {
		t.Fatal("overwrote a settled intent")
	}
	s2, _ := testStore(t)
	e := mustComplete(t, s2, mustPrepare(t, s2, testCommand(1)))
	bad := e.Ref
	bad.ID = "other"
	if err := s2.Confirm(ctx, bad, e.Result); !errors.Is(err, ErrConflict) {
		t.Fatal("confirmed another command")
	}
}

func TestCancellationBeforeCommitNeverAuthorizesAnAttempt(t *testing.T) {
	s, _ := testStore(t)
	ctx, cancel := context.WithCancel(context.Background())
	s.commit = func(tx *sql.Tx) error { cancel(); return tx.Commit() }
	c := testCommand(1)
	if r, err := s.Prepare(ctx, c); err == nil || r.Permit != nil {
		t.Fatal("cancelled commit authorized an attempt")
	}
	s.commit = (*sql.Tx).Commit
	r := mustPrepare(t, s, c)
	if r.State != NeedsCheck {
		t.Fatal("cancellation fabricated an execution result")
	}
}
