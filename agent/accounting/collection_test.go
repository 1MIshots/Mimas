package accounting

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"math"
	"os"
	"path/filepath"
	"sync"
	"testing"
)

func begin(t *testing.T, s *Store, r Run) *Reading {
	t.Helper()
	reading, err := s.BeginCollection(ctx, r)
	check(t, err)
	if reading == nil {
		t.Fatal("no reading ticket")
	}
	return reading
}
func complete(t *testing.T, s *Store, reading *Reading, c map[string]Counters) {
	t.Helper()
	check(t, s.CompleteCollection(ctx, reading, c))
}

// The mark is stored with every batch of its reading. After a reopen the
// batches remain, but the mark of the earlier process is not delivered.
func TestCollectionPersistsWithEveryBatchButOnlyForItsProcess(t *testing.T) {
	s, dir, r := fixture(t, 8)
	reading := begin(t, s, r)
	if pending(t, s).Collected != nil {
		t.Fatal("begun reading already claimed success")
	}
	complete(t, s, reading, map[string]Counters{right: {10, 20}})
	d := pending(t, s)
	if d.Collected == nil || *d.Collected != (Collection{ID: 1, Through: 1}) {
		t.Fatalf("%+v", d)
	}
	s.Close()
	s, err := Open(ctx, dir, identity)
	check(t, err)
	defer s.Close()
	d = pending(t, s)
	if d.Collected != nil || len(d.Batches) != 1 || d.Batches[0].Seq != 1 {
		t.Fatalf("after reopen: %+v", d)
	}
	next := begin(t, s, r)
	complete(t, s, next, map[string]Counters{right: {10, 20}})
	d = pending(t, s)
	if d.Collected == nil || *d.Collected != (Collection{ID: 2, Through: 1}) || len(d.Batches) != 1 {
		t.Fatalf("confirmed zero: %+v", d)
	}
}

func TestBeginClearsOldCollectionBeforeReadingAndOldAckCannotRetireNewOne(t *testing.T) {
	s, _, r := fixture(t, 8)
	first := begin(t, s, r)
	complete(t, s, first, map[string]Counters{right: {1, 1}})
	old := pending(t, s)
	second := begin(t, s, r)
	if pending(t, s).Collected != nil {
		t.Fatal("old mark survives next attempt")
	}
	complete(t, s, second, map[string]Counters{right: {1, 1}})
	check(t, s.Acknowledge(ctx, old, 1))
	fresh := pending(t, s)
	if fresh.Collected == nil || fresh.Collected.ID != 2 {
		t.Fatal("old ACK retired newer zero reading")
	}
	check(t, s.Acknowledge(ctx, fresh, 1))
	if pending(t, s).Collected != nil {
		t.Fatal("zero-reading ACK did not retire mark")
	}
}

func TestAmbiguousCollectionCommitIsIdempotentForTheSameTicket(t *testing.T) {
	s, _, r := fixture(t, 8)
	reading := begin(t, s, r)
	s.commit = func(tx *sql.Tx) error { check(t, tx.Commit()); return errors.New("lost COMMIT response") }
	if err := s.CompleteCollection(ctx, reading, map[string]Counters{right: {3, 4}}); err == nil {
		t.Fatal("ambiguous write claimed success")
	}
	s.commit = (*sql.Tx).Commit
	complete(t, s, reading, map[string]Counters{right: {3, 4}})
	d := pending(t, s)
	if len(d.Batches) != 1 || d.Collected == nil || d.Collected.ID != 1 {
		t.Fatalf("retry created another reading: %+v", d)
	}
	if err := s.CompleteCollection(ctx, reading, map[string]Counters{right: {4, 4}}); !errors.Is(err, ErrReading) {
		t.Fatal("changed reading reused ticket", err)
	}
	check(t, s.Acknowledge(ctx, d, 1))
	complete(t, s, reading, map[string]Counters{right: {3, 4}})
	if pending(t, s).Collected != nil {
		t.Fatal("idempotent completion resurrected ACKed mark")
	}
}

func TestFailedOrUnfinishedCollectionCannotSupplyFreshness(t *testing.T) {
	s, _, r := fixture(t, 1)
	first := begin(t, s, r)
	complete(t, s, first, map[string]Counters{right: {1, 1}})
	failed := begin(t, s, r)
	if err := s.CompleteCollection(ctx, failed, map[string]Counters{right: {2, 2}}); !errors.Is(err, ErrFull) {
		t.Fatal(err)
	}
	d := pending(t, s)
	if d.Collected != nil || len(d.Batches) != 1 || d.Batches[0].Up != 1 {
		t.Fatal(d)
	}
	if err := s.CompleteCollection(ctx, failed, map[string]Counters{right: {1, 1}}); !errors.Is(err, ErrReading) {
		t.Fatal("failed reading ticket reused", err)
	}
	missing := begin(t, s, r)
	if err := s.CompleteCollection(ctx, missing, map[string]Counters{}); !errors.Is(err, ErrCounters) {
		t.Fatal(err)
	}
	if pending(t, s).Collected != nil {
		t.Fatal("failed collection claimed freshness")
	}
	// A crashed/failed external read never calls CompleteCollection.
	begin(t, s, r)
	if pending(t, s).Collected != nil {
		t.Fatal("unfinished reading claimed freshness")
	}
}

func TestCollectionCannotCompleteFromStaleOrForeignTickets(t *testing.T) {
	s, dir, r := fixture(t, 8)
	old := begin(t, s, r)
	current := begin(t, s, r)
	if err := s.CompleteCollection(ctx, old, map[string]Counters{right: {9, 9}}); !errors.Is(err, ErrReading) {
		t.Fatal(err)
	}
	other, err := Open(ctx, dir, identity)
	check(t, err)
	defer other.Close()
	if err = other.CompleteCollection(ctx, current, map[string]Counters{right: {1, 1}}); !errors.Is(err, ErrReading) {
		t.Fatal(err)
	}
	if err = s.CompleteCollection(ctx, nil, nil); !errors.Is(err, ErrReading) {
		t.Fatal(err)
	}
	complete(t, s, current, map[string]Counters{right: {2, 3}})
	// Late completion must not clear the newer committed mark either.
	if err = s.CompleteCollection(ctx, old, map[string]Counters{right: {9, 9}}); !errors.Is(err, ErrReading) {
		t.Fatal(err)
	}
	if d := pending(t, s); d.Collected == nil || d.Collected.ID != 2 {
		t.Fatal(d)
	}
}

func TestEveryMutationOfTheEngineSnapshotInvalidatesCollection(t *testing.T) {
	for _, operation := range []string{"record", "bad record", "final", "restart"} {
		t.Run(operation, func(t *testing.T) {
			s, _, r := fixture(t, 8)
			first := begin(t, s, r)
			complete(t, s, first, map[string]Counters{right: {1, 1}})
			next := begin(t, s, r)
			complete(t, s, next, map[string]Counters{right: {1, 1}})
			switch operation {
			case "record":
				record(t, s, r, map[string]Counters{right: {2, 2}})
			case "bad record":
				if err := s.Record(ctx, r, map[string]Counters{}); !errors.Is(err, ErrCounters) {
					t.Fatal(err)
				}
			case "final":
				check(t, s.Finalize(ctx, r, right, Counters{1, 1}))
			case "restart":
				_, err := s.StartRun(ctx, []string{right})
				check(t, err)
			}
			if pending(t, s).Collected != nil {
				t.Fatal("previous full reading survived snapshot mutation")
			}
			if err := s.CompleteCollection(ctx, next, map[string]Counters{right: {1, 1}}); !errors.Is(err, ErrReading) {
				t.Fatal("old completion survived invalidation", err)
			}
		})
	}
}

func TestPartialAckAndOldByteOnlyDeliveryCannotRetireCollection(t *testing.T) {
	s, _, _ := fixture(t, 8)
	r, err := s.StartRun(ctx, []string{right, rightB})
	check(t, err)
	old := pending(t, s)
	check(t, s.Acknowledge(ctx, old, old.through))
	reading := begin(t, s, r)
	complete(t, s, reading, map[string]Counters{right: {1, 1}, rightB: {2, 2}})
	first, err := s.Pending(ctx, 1)
	check(t, err)
	if first.Collected == nil || first.Collected.Through <= first.through {
		t.Fatal(first)
	}
	check(t, s.Acknowledge(ctx, first, first.through))
	if pending(t, s).Collected == nil {
		t.Fatal("partial ACK retired whole-reading mark")
	}
	last := pending(t, s)
	last.Collected.ID = 999 // detached return value must not mutate durable state
	if pending(t, s).Collected.ID != reading.id {
		t.Fatal("public pointer changed the journal")
	}
	last = pending(t, s)
	check(t, s.Acknowledge(ctx, last, last.through))
	old = pending(t, s) // empty byte-only delivery before the next zero reading
	next := begin(t, s, r)
	complete(t, s, next, map[string]Counters{right: {1, 1}, rightB: {2, 2}})
	// The byte-only empty delivery predates this reading.
	if old.Collected != nil {
		t.Fatal("fixture did not capture a byte-only delivery")
	}
	check(t, s.Acknowledge(ctx, old, old.through))
	if pending(t, s).Collected == nil {
		t.Fatal("byte-only ACK retired collection")
	}
}

func TestCollectionFailureDoesNotCommitPartialCounterChanges(t *testing.T) {
	s, _, _ := fixture(t, 2)
	r, err := s.StartRun(ctx, []string{right, rightB})
	check(t, err)
	old := pending(t, s)
	check(t, s.Acknowledge(ctx, old, old.through))
	record(t, s, r, map[string]Counters{right: {1, 1}, rightB: {1, 1}})
	old = pending(t, s)
	check(t, s.Acknowledge(ctx, old, old.Batches[0].Seq))
	failed := begin(t, s, r)
	if err = s.CompleteCollection(ctx, failed, map[string]Counters{right: {3, 3}, rightB: {4, 4}}); !errors.Is(err, ErrFull) {
		t.Fatal(err)
	}
	old = pending(t, s)
	check(t, s.Acknowledge(ctx, old, old.through))
	next := begin(t, s, r)
	complete(t, s, next, map[string]Counters{right: {3, 3}, rightB: {4, 4}})
	d := pending(t, s)
	if d.Collected == nil || len(d.Batches) != 2 || d.Batches[0].Up != 2 || d.Batches[1].Up != 3 {
		t.Fatal(d)
	}
}

func TestBeginAndCompletionWriteErrorsNeverGrantFreshness(t *testing.T) {
	s, _, r := fixture(t, 8)
	s.commit = func(tx *sql.Tx) error { check(t, tx.Commit()); return errors.New("ambiguous begin") }
	if ticket, err := s.BeginCollection(ctx, r); err == nil || ticket != nil {
		t.Fatalf("%+v %v", ticket, err)
	}
	s.commit = (*sql.Tx).Commit
	if pending(t, s).Collected != nil {
		t.Fatal("begin claimed successful reading")
	}
	reading := begin(t, s, r)
	_, err := s.db.Exec(`CREATE TRIGGER fail_collection BEFORE UPDATE ON accounting BEGIN SELECT RAISE(ABORT,'write failure'); END`)
	check(t, err)
	if err = s.CompleteCollection(ctx, reading, map[string]Counters{right: {1, 1}}); err == nil {
		t.Fatal("SQLite write failure claimed success")
	}
	_, err = s.db.Exec(`DROP TRIGGER fail_collection`)
	check(t, err)
	if d := pending(t, s); d.Collected != nil || len(d.Batches) != 0 {
		t.Fatal(d)
	}
	complete(t, s, reading, map[string]Counters{right: {1, 1}})
	cancelled, cancel := context.WithCancel(ctx)
	s.afterBegin = cancel
	if ticket, err := s.BeginCollection(cancelled, r); err == nil || ticket != nil {
		t.Fatalf("%+v %v", ticket, err)
	}
	s.afterBegin = nil
}

func TestCollectionIDIsMonotonicAcrossRunsAndCannotWrap(t *testing.T) {
	s, _, r := fixture(t, 8)
	first := begin(t, s, r)
	complete(t, s, first, map[string]Counters{right: {}})
	r, err := s.StartRun(ctx, []string{right})
	check(t, err)
	next := begin(t, s, r)
	complete(t, s, next, map[string]Counters{right: {}})
	if d := pending(t, s); d.Collected == nil || d.Collected.ID != 2 {
		t.Fatal(d)
	}
	check(t, s.change(ctx, func(v *state) error { v.clearCollection(); v.Readings = math.MaxInt64; return nil }))
	if ticket, err := s.BeginCollection(ctx, r); !errors.Is(err, ErrOverflow) || ticket != nil {
		t.Fatalf("%+v %v", ticket, err)
	}
}

func TestCollectionFormatVersionRefusesAnOlderJournalWithoutReset(t *testing.T) {
	s, dir, _ := fixture(t, 8)
	_, err := s.db.Exec(`PRAGMA user_version=1`)
	check(t, err)
	check(t, s.Close())
	path := filepath.Join(dir, databaseName)
	before, err := os.ReadFile(path)
	check(t, err)
	if _, err = Open(ctx, dir, identity); !errors.Is(err, ErrInvalid) {
		t.Fatal(err)
	}
	after, err := os.ReadFile(path)
	check(t, err)
	if string(before) != string(after) {
		t.Fatal("old format was changed on refusal")
	}
}

func TestConcurrentCollectionsAllocateUniqueDurableGenerations(t *testing.T) {
	s, dir, r := fixture(t, 8)
	other, err := Open(ctx, dir, identity)
	check(t, err)
	defer other.Close()
	type attempt struct {
		store  *Store
		ticket *Reading
		err    error
	}
	start := make(chan struct{})
	results := make(chan attempt, 16)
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
			ticket, err := writer.BeginCollection(ctx, r)
			results <- attempt{writer, ticket, err}
		}()
	}
	close(start)
	wg.Wait()
	close(results)
	seen := map[int64]bool{}
	for result := range results {
		check(t, result.err)
		id := result.ticket.id
		if id < 1 || id > 16 || seen[id] {
			t.Fatal("reading generation reused", id)
		}
		seen[id] = true
		err := result.store.CompleteCollection(ctx, result.ticket, map[string]Counters{right: {5, 6}})
		if id == 16 {
			check(t, err)
		} else if !errors.Is(err, ErrReading) {
			t.Fatal("obsolete concurrent reading completed", id, err)
		}
	}
	d := pending(t, s)
	if len(d.Batches) != 1 || d.Collected == nil || d.Collected.ID != 16 {
		t.Fatal(d)
	}
}

func TestInvalidCollectionMetadataIsRefusedOnOpen(t *testing.T) {
	cases := map[string]func(*state){
		"negative generation":            func(v *state) { v.Readings = -1 },
		"completed beyond generation":    func(v *state) { v.CompletedReading = v.Readings + 1 },
		"active with completed result":   func(v *state) { v.ActiveReading = true },
		"missing completion hash":        func(v *state) { v.CompletedHash = [32]byte{} },
		"hash without completion":        func(v *state) { v.CompletedReading = 0; v.Collection = nil },
		"mark refers to another reading": func(v *state) { v.Collection.ID++ },
		"mark beyond queued bytes":       func(v *state) { v.Collection.Through = v.NextSeq + 1 },
		"negative mark boundary":         func(v *state) { v.Collection.Through = -1 },
		"reading without an engine": func(v *state) {
			v.Run = Run{}
			v.Last = map[string]Counters{}
			v.NextSeq = 0
			v.Pending = nil
			v.Collection.Through = 0
		},
	}
	for name, damage := range cases {
		t.Run(name, func(t *testing.T) {
			s, dir, r := fixture(t, 8)
			ticket := begin(t, s, r)
			complete(t, s, ticket, map[string]Counters{right: {1, 1}})
			v, err := load(ctx, s.db)
			check(t, err)
			damage(&v)
			encoded, err := json.Marshal(v)
			check(t, err)
			_, err = s.db.Exec(`UPDATE accounting SET data=?`, encoded)
			check(t, err)
			check(t, s.Close())
			if _, err = Open(ctx, dir, identity); !errors.Is(err, ErrInvalid) {
				t.Fatal(err)
			}
		})
	}
}

func TestCompletedEmptyReadingTreatsNilAndEmptyMapAsOneSnapshot(t *testing.T) {
	s, _, r := fixture(t, 8)
	check(t, s.Finalize(ctx, r, right, Counters{}))
	ticket := begin(t, s, r)
	complete(t, s, ticket, nil)
	complete(t, s, ticket, map[string]Counters{})
	d := pending(t, s)
	if d.Collected == nil || d.Collected.ID != 1 || d.Collected.Through != 1 || len(d.Batches) != 1 {
		t.Fatal(d)
	}
}
