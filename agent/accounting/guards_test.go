package accounting

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"math"
	"os"
	"path/filepath"
	"reflect"
	"runtime"
	"sync"
	"testing"
)

const rightB = "00000000-0000-0000-0000-000000000003"

var ctx = context.Background()

func fixture(t *testing.T, capacity int) (*Store, string, Run) {
	t.Helper()
	dir := filepath.Join(t.TempDir(), "state ? # учёт")
	s, err := Create(ctx, dir, identity, capacity)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { s.Close() })
	r, err := s.StartRun(ctx, []string{right})
	if err != nil {
		t.Fatal(err)
	}
	return s, dir, r
}
func check(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}
func record(t *testing.T, s *Store, r Run, c map[string]Counters) {
	t.Helper()
	check(t, s.Record(ctx, r, c))
}
func pending(t *testing.T, s *Store) *Delivery {
	t.Helper()
	d, err := s.Pending(ctx, 128)
	check(t, err)
	return d
}
func status(t *testing.T, s *Store) Status {
	t.Helper()
	v, err := s.Status(ctx)
	check(t, err)
	return v
}

func TestWholeReadingRollsBackWhenQueueIsFull(t *testing.T) {
	s, _, r := fixture(t, 2)
	r, err := s.StartRun(ctx, []string{right, rightB})
	check(t, err)
	// The previous run generated one lost; free it first.
	d := pending(t, s)
	check(t, s.Acknowledge(ctx, d, d.through))
	record(t, s, r, map[string]Counters{right: {1, 2}, rightB: {3, 4}})
	d = pending(t, s)
	check(t, s.Acknowledge(ctx, d, d.Batches[0].Seq))
	before := status(t, s)
	if err = s.Record(ctx, r, map[string]Counters{right: {5, 6}, rightB: {7, 8}}); !errors.Is(err, ErrFull) {
		t.Fatal(err)
	}
	if status(t, s) != before {
		t.Fatal("partial reading committed")
	}
	d = pending(t, s)
	check(t, s.Acknowledge(ctx, d, d.through))
	record(t, s, r, map[string]Counters{right: {5, 6}, rightB: {7, 8}})
	d = pending(t, s)
	if len(d.Batches) != 2 || d.Batches[0].Up != 4 || d.Batches[1].Up != 4 {
		t.Fatal(d.Batches)
	}
}

func TestBadCountersNeverBecomeZeroOrAnotherRun(t *testing.T) {
	s, _, r := fixture(t, 8)
	record(t, s, r, map[string]Counters{right: {10, 20}})
	before := pending(t, s).Batches
	for _, c := range []map[string]Counters{{}, {right: {9, 20}}, {right: {10, 19}}, {right: {10, 20}, rightB: {1, 1}}, {right: {-1, 2}}} {
		if err := s.Record(ctx, r, c); !errors.Is(err, ErrCounters) {
			t.Fatalf("%v: %v", c, err)
		}
		if !reflect.DeepEqual(before, pending(t, s).Batches) {
			t.Fatal("bad reading changed pending data")
		}
	}
	if err := s.Record(ctx, Run{r.ID, r.CounterEpoch + 1}, map[string]Counters{right: {11, 21}}); !errors.Is(err, ErrRun) {
		t.Fatal(err)
	}
	if err := s.Finalize(ctx, Run{"foreign", r.CounterEpoch}, right, Counters{11, 21}); !errors.Is(err, ErrRun) {
		t.Fatal(err)
	}
}

func TestFinalAndLostPreserveCumulativeChains(t *testing.T) {
	s, _, r := fixture(t, 12)
	r, err := s.StartRun(ctx, []string{right, rightB})
	check(t, err)
	record(t, s, r, map[string]Counters{right: {10, 20}, rightB: {30, 40}})
	check(t, s.Finalize(ctx, r, right, Counters{12, 23}))
	if err = s.Finalize(ctx, r, right, Counters{12, 23}); !errors.Is(err, ErrCounters) {
		t.Fatal(err)
	}
	record(t, s, r, map[string]Counters{right: {12, 23}, rightB: {31, 41}})
	record(t, s, r, map[string]Counters{rightB: {31, 41}})
	if err = s.Record(ctx, r, map[string]Counters{right: {13, 23}, rightB: {31, 41}}); !errors.Is(err, ErrCounters) {
		t.Fatal(err)
	}
	next, err := s.StartRun(ctx, []string{right})
	check(t, err)
	if next.CounterEpoch != r.CounterEpoch+1 || next.ID == r.ID {
		t.Fatal("engine identity reused")
	}
	d := pending(t, s)
	last := d.Batches[len(d.Batches)-1]
	if last.Kind != "lost" || last.EntitlementID != rightB || last.CumUp != 31 || last.Up != 0 || last.EngineRun != r.ID {
		t.Fatal(d.Batches)
	}
	record(t, s, next, map[string]Counters{right: {2, 3}})
	d = pending(t, s)
	last = d.Batches[len(d.Batches)-1]
	if last.CounterEpoch != next.CounterEpoch || last.Up != 2 || last.CumUp != 2 {
		t.Fatal(last)
	}
}

func TestRestartWaitsForLostRecordsToFit(t *testing.T) {
	s, _, r := fixture(t, 1)
	record(t, s, r, map[string]Counters{right: {1, 1}})
	before := status(t, s)
	if out, err := s.StartRun(ctx, []string{right}); !errors.Is(err, ErrFull) || out != (Run{}) {
		t.Fatalf("%+v %v", out, err)
	}
	if status(t, s) != before {
		t.Fatal("engine started without room for lost")
	}
	d := pending(t, s)
	check(t, s.Acknowledge(ctx, d, 1))
	next, err := s.StartRun(ctx, []string{right})
	check(t, err)
	if next.CounterEpoch != 2 || pending(t, s).Batches[0].Kind != "lost" {
		t.Fatal(next)
	}
}

func TestAckBoundToActualDeliveryAndHandle(t *testing.T) {
	s, dir, r := fixture(t, 4)
	record(t, s, r, map[string]Counters{right: {1, 1}})
	record(t, s, r, map[string]Counters{right: {2, 2}})
	d, err := s.Pending(ctx, 1)
	check(t, err)
	if err = s.Acknowledge(ctx, d, 2); !errors.Is(err, ErrInvalid) {
		t.Fatal("accepted ACK beyond sent prefix", err)
	}
	other, err := Open(ctx, dir, identity)
	check(t, err)
	defer other.Close()
	if err = other.Acknowledge(ctx, d, 1); !errors.Is(err, ErrInvalid) {
		t.Fatal("foreign handle ACK", err)
	}
	if err = s.Acknowledge(ctx, nil, 0); !errors.Is(err, ErrInvalid) {
		t.Fatal(err)
	}
	check(t, s.Acknowledge(ctx, d, 1))
	check(t, s.Acknowledge(ctx, d, 0))
	check(t, s.Acknowledge(ctx, d, 1))
	if p := pending(t, s); len(p.Batches) != 1 || p.Batches[0].Seq != 2 {
		t.Fatal(p)
	}
}

func TestConcurrentHandlesCannotDuplicateDeltas(t *testing.T) {
	s, dir, r := fixture(t, 4)
	other, err := Open(ctx, dir, identity)
	check(t, err)
	defer other.Close()
	start := make(chan struct{})
	errs := make(chan error, 16)
	var wg sync.WaitGroup
	for i := range 16 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			<-start
			writer := s
			if i%2 != 0 {
				writer = other
			}
			errs <- writer.Record(ctx, r, map[string]Counters{right: {7, 8}})
		}()
	}
	close(start)
	wg.Wait()
	close(errs)
	for err := range errs {
		check(t, err)
	}
	if d := pending(t, s); len(d.Batches) != 1 || d.Batches[0].Up != 7 {
		t.Fatal(d)
	}
}

func TestWriteAndAmbiguousCommitErrorsNeverLoseOrDoubleBytes(t *testing.T) {
	s, _, r := fixture(t, 4)
	s.commit = func(*sql.Tx) error { return errors.New("commit failed") }
	if err := s.Record(ctx, r, map[string]Counters{right: {10, 20}}); err == nil {
		t.Fatal("false commit success")
	}
	s.commit = (*sql.Tx).Commit
	if len(pending(t, s).Batches) != 0 {
		t.Fatal("failed transaction leaked")
	}
	s.commit = func(tx *sql.Tx) error { check(t, tx.Commit()); return errors.New("ambiguous commit") }
	if err := s.Record(ctx, r, map[string]Counters{right: {10, 20}}); err == nil {
		t.Fatal("ambiguous write claimed success")
	}
	s.commit = (*sql.Tx).Commit
	record(t, s, r, map[string]Counters{right: {10, 20}})
	if d := pending(t, s); len(d.Batches) != 1 || d.Batches[0].Up != 10 {
		t.Fatal(d)
	}
	d := pending(t, s)
	s.commit = func(*sql.Tx) error { return errors.New("ack failed") }
	if err := s.Acknowledge(ctx, d, d.through); err == nil {
		t.Fatal("false ACK commit")
	}
	s.commit = (*sql.Tx).Commit
	if len(pending(t, s).Batches) != 1 {
		t.Fatal("uncommitted ACK dropped bytes")
	}
}

func TestFailedRunCreationNeverReturnsLaunchIdentity(t *testing.T) {
	s, _, _ := fixture(t, 4)
	before := status(t, s)
	s.commit = func(tx *sql.Tx) error { check(t, tx.Commit()); return errors.New("ambiguous start") }
	out, err := s.StartRun(ctx, []string{right})
	if err == nil || out != (Run{}) {
		t.Fatalf("%+v %v", out, err)
	}
	s.commit = (*sql.Tx).Commit
	if status(t, s).Run.CounterEpoch != before.Run.CounterEpoch+1 {
		t.Fatal("test did not commit ambiguously")
	}
}

func TestCancellationRollsBackTheWholeReading(t *testing.T) {
	s, _, r := fixture(t, 4)
	cancelled, cancel := context.WithCancel(ctx)
	s.afterBegin = cancel
	if err := s.Record(cancelled, r, map[string]Counters{right: {1, 1}}); err == nil {
		t.Fatal("cancelled write succeeded")
	}
	s.afterBegin = nil
	if len(pending(t, s).Batches) != 0 {
		t.Fatal("cancelled write leaked")
	}
}

func TestIntegerLimitsAndDeliverySumNeverWrap(t *testing.T) {
	s, _, r := fixture(t, 8)
	if err := s.Record(ctx, r, map[string]Counters{right: {math.MaxInt64, 1}}); !errors.Is(err, ErrOverflow) {
		t.Fatal(err)
	}
	record(t, s, r, map[string]Counters{right: {math.MaxInt64, 0}})
	check(t, s.Finalize(ctx, r, right, Counters{math.MaxInt64, 1}))
	d := pending(t, s)
	if len(d.Batches) != 1 {
		t.Fatal("delivery sum overflow", d)
	}
	check(t, s.Acknowledge(ctx, d, 1))
	if d = pending(t, s); len(d.Batches) != 1 || d.Batches[0].Down != 1 {
		t.Fatal(d)
	}
	check(t, s.change(ctx, func(v *state) error {
		v.Pending = nil
		v.AckedSeq = math.MaxInt64
		v.NextSeq = math.MaxInt64
		v.Run.CounterEpoch = math.MaxInt64
		return nil
	}))
	if _, err := s.StartRun(ctx, nil); !errors.Is(err, ErrOverflow) {
		t.Fatal(err)
	}
}

func TestUnsafeOrForeignStateNeverBecomesEmpty(t *testing.T) {
	s, dir, _ := fixture(t, 4)
	s.Close()
	for _, id := range []Identity{{identity.NodeID, 2}, {right, 1}} {
		if _, err := Open(ctx, dir, id); !errors.Is(err, ErrIdentity) {
			t.Fatal(err)
		}
	}
	if _, err := Create(ctx, dir, identity, 4); err == nil {
		t.Fatal("overwrote state")
	}
	if _, err := Open(ctx, filepath.Join(t.TempDir(), "missing"), identity); err == nil {
		t.Fatal("created missing state")
	}
	if runtime.GOOS != "windows" {
		check(t, os.Chmod(filepath.Join(dir, databaseName), 0644))
		if _, err := Open(ctx, dir, identity); err == nil {
			t.Fatal("public file accepted")
		}
		check(t, os.Chmod(filepath.Join(dir, databaseName), 0600))
		link := filepath.Join(t.TempDir(), "link")
		check(t, os.Symlink(dir, link))
		if _, err := Open(ctx, link, identity); err == nil {
			t.Fatal("symlink accepted")
		}
	}
	db, err := connect(filepath.Join(dir, databaseName), false)
	check(t, err)
	_, err = db.Exec(`PRAGMA user_version=9`)
	check(t, err)
	db.Close()
	if _, err := Open(ctx, dir, identity); !errors.Is(err, ErrInvalid) {
		t.Fatal(err)
	}
}

func TestInvalidCreationAndInputsDoNotChangeState(t *testing.T) {
	for _, id := range []Identity{{"bad", 1}, {identity.NodeID, 0}} {
		dir := filepath.Join(t.TempDir(), "new")
		if _, err := Create(ctx, dir, id, 4); !errors.Is(err, ErrInvalid) {
			t.Fatal(err)
		}
		if _, err := os.Stat(dir); !os.IsNotExist(err) {
			t.Fatal("bad identity touched disk")
		}
	}
	for _, cap := range []int{0, -1, MaxPending + 1} {
		dir := filepath.Join(t.TempDir(), "new")
		if _, err := Create(ctx, dir, identity, cap); !errors.Is(err, ErrInvalid) {
			t.Fatal(err)
		}
		if _, err := os.Stat(dir); !os.IsNotExist(err) {
			t.Fatal("invalid create touched disk")
		}
	}
	s, _, _ := fixture(t, 4)
	before := status(t, s)
	for _, ids := range [][]string{{"bad"}, {right, right}} {
		if _, err := s.StartRun(ctx, ids); !errors.Is(err, ErrInvalid) {
			t.Fatal(err)
		}
	}
	for _, limit := range []int{0, -1, MaxDelivery + 1} {
		if _, err := s.Pending(ctx, limit); !errors.Is(err, ErrInvalid) {
			t.Fatal(err)
		}
	}
	if status(t, s) != before {
		t.Fatal("invalid input changed state")
	}
}

func TestDurabilityOnEveryConnectionAndImmediateWriteLock(t *testing.T) {
	s, dir, r := fixture(t, 4)
	if s.db.Stats().MaxOpenConnections != 1 {
		t.Fatal("unbounded pool")
	}
	s.db.SetMaxIdleConns(0)
	for range 2 {
		for name, want := range map[string]int{"synchronous": 2, "wal_autocheckpoint": 256, "max_page_count": 4096} {
			var got int
			check(t, s.db.QueryRow("PRAGMA "+name).Scan(&got))
			if got != want {
				t.Fatalf("%s: %d", name, got)
			}
		}
		var mode string
		check(t, s.db.QueryRow(`PRAGMA journal_mode`).Scan(&mode))
		if mode != "wal" {
			t.Fatal(mode)
		}
	}
	other, err := connect(filepath.Join(dir, databaseName), false)
	check(t, err)
	defer other.Close()
	_, err = other.Exec(`PRAGMA busy_timeout=0`)
	check(t, err)
	s.afterBegin = func() {
		conn, err := other.Conn(ctx)
		check(t, err)
		defer conn.Close()
		_, err = conn.ExecContext(ctx, `BEGIN IMMEDIATE`)
		if err == nil {
			conn.ExecContext(ctx, `ROLLBACK`)
			t.Fatal("write did not begin with a database lock")
		}
	}
	record(t, s, r, map[string]Counters{right: {1, 1}})
	s.afterBegin = nil
}

func TestSequenceExhaustionCannotWrap(t *testing.T) {
	s, _, r := fixture(t, 4)
	check(t, s.change(ctx, func(v *state) error { v.NextSeq = math.MaxInt64; v.AckedSeq = math.MaxInt64; return nil }))
	if err := s.Record(ctx, r, map[string]Counters{right: {1, 1}}); !errors.Is(err, ErrOverflow) {
		t.Fatal(err)
	}
	if status(t, s).NextSeq != math.MaxInt64 {
		t.Fatal("wrapped sequence")
	}
}

func TestInvalidStoredSnapshotIsRefused(t *testing.T) {
	s, dir, _ := fixture(t, 4)
	v, err := load(ctx, s.db)
	check(t, err)
	v.NextSeq = 8
	data, err := json.Marshal(v)
	check(t, err)
	_, err = s.db.Exec(`UPDATE accounting SET data=?`, data)
	check(t, err)
	s.Close()
	if _, err = Open(ctx, dir, identity); !errors.Is(err, ErrInvalid) {
		t.Fatal(err)
	}
}

func TestSqliteWriteErrorKeepsReadingAndOutboxAtomic(t *testing.T) {
	s, _, r := fixture(t, 4)
	record(t, s, r, map[string]Counters{right: {5, 6}})
	_, err := s.db.Exec(`CREATE TRIGGER fail_write BEFORE UPDATE ON accounting BEGIN SELECT RAISE(ABORT,'write failure'); END`)
	check(t, err)
	if err = s.Record(ctx, r, map[string]Counters{right: {8, 10}}); err == nil {
		t.Fatal("SQLite error reported success")
	}
	if d := pending(t, s); len(d.Batches) != 1 || d.Batches[0].Up != 5 {
		t.Fatal(d)
	}
	_, err = s.db.Exec(`DROP TRIGGER fail_write`)
	check(t, err)
	record(t, s, r, map[string]Counters{right: {8, 10}})
	if d := pending(t, s); len(d.Batches) != 2 || d.Batches[1].Up != 3 || d.Batches[1].Down != 4 {
		t.Fatal(d)
	}
}
