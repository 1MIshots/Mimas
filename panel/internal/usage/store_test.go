package usage

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"sync"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/accessstate"
	"github.com/1mishots/mimas/panel/internal/db"
	"github.com/1mishots/mimas/panel/internal/dbtest"
	"github.com/1mishots/mimas/panel/internal/schema"
)

// ADR-0012, MIM-QUOTA-001: batches unique by (node, seq), applied in order
// exactly once, the cumulative chain per (node, epoch, right) checked, a
// lost tail marked uncertain, and only rights of the node's Access State.

func testCtx(t *testing.T) context.Context {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	t.Cleanup(cancel)
	return ctx
}

func fixture(t *testing.T) (*Store, *pgxpool.Pool) {
	t.Helper()
	database := dbtest.Fresh(t)
	if _, err := schema.Migrate(testCtx(t), database.OwnerURL); err != nil {
		t.Fatal(err)
	}
	pool, err := db.Open(testCtx(t), database.AppURL)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(pool.Close)
	return New(pool), pool
}

// rights creates active rights; nodes then created get them in their Access State.
func rights(t *testing.T, pool *pgxpool.Pool, names ...string) []string {
	t.Helper()
	var ids []string
	for _, name := range names {
		var id string
		if err := pool.QueryRow(testCtx(t), `WITH u AS (INSERT INTO mimas.users (handle) VALUES ($1) RETURNING id)
			INSERT INTO mimas.entitlements (user_id, source, integration, external_id, version, state)
			SELECT id, 'external', 'shop', $1, 1, 'active' FROM u RETURNING id`, name).Scan(&id); err != nil {
			t.Fatal(err)
		}
		ids = append(ids, id)
	}
	return ids
}

func node(t *testing.T, pool *pgxpool.Pool, name string) string {
	t.Helper()
	var id string
	if err := pool.QueryRow(testCtx(t), `INSERT INTO mimas.nodes (name) VALUES ($1) RETURNING id`, name).Scan(&id); err != nil {
		t.Fatal(err)
	}
	if err := accessstate.New(pool).Ensure(testCtx(t), nil, id); err != nil {
		t.Fatal(err)
	}
	return id
}

func batch(seq, epoch int64, right, kind string, up, down, cumUp, cumDown int64) Batch {
	return Batch{Seq: seq, CounterEpoch: epoch, EngineRun: fmt.Sprint("run-", epoch), EntitlementID: right, Kind: kind,
		Up: up, Down: down, CumUp: cumUp, CumDown: cumDown}
}

func usageOf(t *testing.T, s *Store, right string) Usage {
	t.Helper()
	u, err := s.Of(testCtx(t), right)
	if err != nil {
		t.Fatal(err)
	}
	return u
}

func TestBatchesAreAppliedInOrderExactlyOnce(t *testing.T) {
	s, pool := fixture(t)
	r := rights(t, pool, "alice")[0]
	n := node(t, pool, "eu-1")
	b1 := batch(1, 1, r, KindUsage, 10, 100, 10, 100)
	b2 := batch(2, 1, r, KindUsage, 5, 50, 15, 150)
	if acked, err := s.Ingest(testCtx(t), nil, n, []Batch{b2, b1}); err != nil || acked != 2 {
		t.Fatalf("first delivery (out of order in the request): %d %v", acked, err)
	}
	// The same batches again (a lost acknowledgement): nothing doubles.
	if acked, err := s.Ingest(testCtx(t), nil, n, []Batch{b1, b2}); err != nil || acked != 2 {
		t.Fatalf("repeat: %d %v", acked, err)
	}
	if u := usageOf(t, s, r); u != (Usage{Up: 15, Down: 150}) {
		t.Fatalf("after a repeat: %+v", u)
	}
	// A gap: batch 4 without 3 is not stored.
	b3 := batch(3, 1, r, KindUsage, 1, 1, 16, 151)
	b4 := batch(4, 1, r, KindUsage, 2, 2, 18, 153)
	if acked, err := s.Ingest(testCtx(t), nil, n, []Batch{b4}); err != nil || acked != 2 {
		t.Fatalf("after a gap: %d %v", acked, err)
	}
	if u := usageOf(t, s, r); u != (Usage{Up: 15, Down: 150}) {
		t.Fatalf("a batch after a gap was counted: %+v", u)
	}
	if acked, err := s.Ingest(testCtx(t), nil, n, []Batch{b3, b4}); err != nil || acked != 4 {
		t.Fatalf("in order again: %d %v", acked, err)
	}
	// A later delivery continues the chain stored by the earlier ones.
	if acked, err := s.Ingest(testCtx(t), nil, n, []Batch{batch(5, 1, r, KindUsage, 2, 7, 20, 160)}); err != nil || acked != 5 {
		t.Fatalf("continuing the chain: %d %v", acked, err)
	}
	if u := usageOf(t, s, r); u != (Usage{Up: 20, Down: 160}) {
		t.Fatalf("final usage: %+v", u)
	}
	if acked, err := s.Acked(testCtx(t), n); err != nil || acked != 5 {
		t.Fatalf("acked: %d %v", acked, err)
	}
}

func TestAStoredSeqWithOtherContentIsAConflict(t *testing.T) {
	s, pool := fixture(t)
	r := rights(t, pool, "alice")[0]
	n := node(t, pool, "eu-1")
	if _, err := s.Ingest(testCtx(t), nil, n, []Batch{batch(1, 1, r, KindUsage, 10, 10, 10, 10)}); err != nil {
		t.Fatal(err)
	}
	changed := batch(1, 1, r, KindUsage, 11, 10, 11, 10)
	next := batch(2, 1, r, KindUsage, 1, 1, 11, 11)
	if _, err := s.Ingest(testCtx(t), nil, n, []Batch{changed, next}); !errors.Is(err, ErrConflict) {
		t.Fatalf("changed content: %v", err)
	}
	// The whole delivery is rolled back: batch 2 was not applied.
	if acked, _ := s.Acked(testCtx(t), n); acked != 1 {
		t.Fatalf("acked after a conflict: %d", acked)
	}
	if u := usageOf(t, s, r); u != (Usage{Up: 10, Down: 10}) {
		t.Fatalf("usage after a conflict: %+v", u)
	}
}

func TestTheCumulativeChainIsChecked(t *testing.T) {
	s, pool := fixture(t)
	r := rights(t, pool, "alice")[0]
	n := node(t, pool, "eu-1")
	if _, err := s.Ingest(testCtx(t), nil, n, []Batch{batch(1, 1, r, KindUsage, 10, 10, 10, 10)}); err != nil {
		t.Fatal(err)
	}
	for name, b := range map[string]Batch{
		"cumulative up does not continue":   batch(2, 1, r, KindUsage, 5, 5, 16, 15),
		"cumulative down does not continue": batch(2, 1, r, KindUsage, 5, 5, 15, 14),
	} {
		if _, err := s.Ingest(testCtx(t), nil, n, []Batch{b}); !errors.Is(err, ErrChain) {
			t.Fatalf("%s: %v", name, err)
		}
	}
	// A new counter epoch starts from zero.
	if _, err := s.Ingest(testCtx(t), nil, n, []Batch{batch(2, 2, r, KindUsage, 3, 4, 3, 4)}); err != nil {
		t.Fatalf("new epoch from zero: %v", err)
	}
	// An older epoch after a newer one breaks the order of the journal.
	if _, err := s.Ingest(testCtx(t), nil, n, []Batch{batch(3, 1, r, KindUsage, 1, 1, 11, 11)}); !errors.Is(err, ErrChain) {
		t.Fatalf("epoch going back: %v", err)
	}
	if u := usageOf(t, s, r); u != (Usage{Up: 13, Down: 14}) {
		t.Fatalf("usage: %+v", u)
	}
}

func TestALostRecordMarksTheUsageUncertain(t *testing.T) {
	s, pool := fixture(t)
	ids := rights(t, pool, "alice", "bob")
	alice, bob := ids[0], ids[1]
	n := node(t, pool, "eu-1")
	if _, err := s.Ingest(testCtx(t), nil, n, []Batch{
		batch(1, 1, alice, KindUsage, 10, 10, 10, 10),
		batch(2, 1, alice, KindLost, 0, 0, 10, 10), // the engine run ended; the tail is unknown
		batch(3, 1, bob, KindFinal, 4, 4, 4, 4),    // bob was removed and read last
		batch(4, 2, alice, KindUsage, 1, 1, 1, 1),
	}); err != nil {
		t.Fatal(err)
	}
	if u := usageOf(t, s, alice); u != (Usage{Up: 11, Down: 11, Uncertain: true}) {
		t.Fatalf("alice: %+v", u)
	}
	if u := usageOf(t, s, bob); u != (Usage{Up: 4, Down: 4}) {
		t.Fatalf("bob: %+v", u)
	}
	if _, err := s.Ingest(testCtx(t), nil, n, []Batch{batch(5, 2, alice, KindLost, 1, 0, 2, 1)}); !errors.Is(err, ErrInvalid) {
		t.Fatalf("a lost record with bytes: %v", err)
	}
}

func TestOnlyRightsOfTheNodesAccessStateAreAccepted(t *testing.T) {
	s, pool := fixture(t)
	alice := rights(t, pool, "alice")[0]
	n := node(t, pool, "eu-1")
	later := rights(t, pool, "mallory")[0] // created after the node's instance and never changed: not in its set
	if _, err := s.Ingest(testCtx(t), nil, n, []Batch{batch(1, 1, later, KindUsage, 1, 1, 1, 1)}); !errors.Is(err, ErrForeignRight) {
		t.Fatalf("a right outside the node's access state: %v", err)
	}
	if _, err := s.Ingest(testCtx(t), nil, n, []Batch{batch(1, 1, alice, KindUsage, 1, 1, 1, 1)}); err != nil {
		t.Fatal(err)
	}
}

func TestInvalidBatchesAreRefused(t *testing.T) {
	s, pool := fixture(t)
	r := rights(t, pool, "alice")[0]
	n := node(t, pool, "eu-1")
	good := batch(1, 1, r, KindUsage, 1, 1, 1, 1)
	for name, change := range map[string]func(*Batch){
		"seq 0":                  func(b *Batch) { b.Seq = 0 },
		"epoch 0":                func(b *Batch) { b.CounterEpoch = 0 },
		"no engine run":          func(b *Batch) { b.EngineRun = "" },
		"long engine run":        func(b *Batch) { b.EngineRun = fmt.Sprintf("%065d", 0) },
		"bad right":              func(b *Batch) { b.EntitlementID = "alice" },
		"unknown kind":           func(b *Batch) { b.Kind = "reset" },
		"negative bytes":         func(b *Batch) { b.Up, b.CumUp = -1, 0 },
		"cumulative below delta": func(b *Batch) { b.CumDown = 0 },
	} {
		b := good
		change(&b)
		if _, err := s.Ingest(testCtx(t), nil, n, []Batch{b}); !errors.Is(err, ErrInvalid) {
			t.Errorf("%s: %v", name, err)
		}
	}
	many := make([]Batch, MaxBatches+1)
	for i := range many {
		many[i] = batch(int64(i+1), 1, r, KindUsage, 1, 1, int64(i+1), int64(i+1))
	}
	if _, err := s.Ingest(testCtx(t), nil, n, many); !errors.Is(err, ErrInvalid) {
		t.Fatalf("too many batches: %v", err)
	}
	if acked, _ := s.Acked(testCtx(t), n); acked != 0 {
		t.Fatalf("something was applied: %d", acked)
	}
}

// Two nodes deliver usage of the same rights at once: every byte is counted
// once and the deliveries finish (the ledger rows are locked in one order).
func TestParallelDeliveriesOfTwoNodesCountEveryByteOnce(t *testing.T) {
	s, pool := fixture(t)
	ids := rights(t, pool, "a", "b", "c", "d")
	nodes := []string{node(t, pool, "eu-1"), node(t, pool, "eu-2")}
	const rounds = 20
	var wg sync.WaitGroup
	errs := make(chan error, len(nodes))
	for k, n := range nodes {
		wg.Add(1)
		go func() {
			defer wg.Done()
			cum := map[string]int64{}
			seq := int64(0)
			for round := range rounds {
				var batches []Batch
				for i := range ids {
					// The two nodes touch the rights in opposite orders.
					right := ids[i]
					if k == 1 {
						right = ids[len(ids)-1-i]
					}
					seq++
					cum[right] += int64(round + 1)
					batches = append(batches, batch(seq, 1, right, KindUsage, int64(round+1), 0, cum[right], 0))
				}
				if _, err := s.Ingest(context.Background(), nil, n, batches); err != nil {
					errs <- err
					return
				}
			}
		}()
	}
	wg.Wait()
	close(errs)
	for err := range errs {
		t.Fatal(err)
	}
	want := int64(2 * rounds * (rounds + 1) / 2)
	for _, right := range ids {
		if u := usageOf(t, s, right); u.Up != want {
			t.Fatalf("right %s: %d bytes, want %d", right, u.Up, want)
		}
	}
}

// The same delivery of one node twice at once (resent while the first is
// still in flight). The first is held inside its transaction on the right's
// ledger row; the second starts while the first has not committed: it must
// wait for the node's progress row and then see the batches stored, not
// insert them again.
func TestParallelDeliveriesOfOneNodeApplyOnce(t *testing.T) {
	s, pool := fixture(t)
	r := rights(t, pool, "alice")[0]
	n := node(t, pool, "eu-1")
	batches := []Batch{batch(1, 1, r, KindUsage, 10, 10, 10, 10), batch(2, 1, r, KindUsage, 1, 1, 11, 11)}
	// The node's progress row and the right's ledger row exist, as after
	// earlier deliveries.
	if _, err := s.Ingest(testCtx(t), nil, n, nil); err != nil {
		t.Fatal(err)
	}
	if _, err := pool.Exec(testCtx(t), `INSERT INTO mimas.quota_ledger (entitlement_id) VALUES ($1)`, r); err != nil {
		t.Fatal(err)
	}
	hold, err := pool.Begin(testCtx(t))
	if err != nil {
		t.Fatal(err)
	}
	defer hold.Rollback(context.Background())
	if _, err := hold.Exec(testCtx(t), `SELECT 1 FROM mimas.quota_ledger WHERE entitlement_id = $1 FOR UPDATE`, r); err != nil {
		t.Fatal(err)
	}
	type result struct {
		acked int64
		err   error
	}
	first, second := make(chan result, 1), make(chan result, 1)
	deliver := func(out chan result) {
		acked, err := s.Ingest(context.Background(), nil, n, batches)
		out <- result{acked, err}
	}
	waiting := func(want int) {
		t.Helper()
		deadline := time.Now().Add(5 * time.Second)
		for {
			var count int
			if err := pool.QueryRow(testCtx(t), `SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()
				AND wait_event_type = 'Lock'`).Scan(&count); err != nil {
				t.Fatal(err)
			}
			if count >= want {
				return
			}
			if time.Now().After(deadline) {
				t.Fatalf("%d deliveries waiting for a lock, want %d", count, want)
			}
			time.Sleep(10 * time.Millisecond)
		}
	}
	go deliver(first)
	waiting(1) // the first wrote its batches and waits for the ledger row
	go deliver(second)
	waiting(2) // the second waits too: for the progress row (or, without it, for the batch rows)
	if err := hold.Commit(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	for _, ch := range []chan result{first, second} {
		if res := <-ch; res.err != nil || res.acked != 2 {
			t.Fatalf("a delivery: acked %d, %v", res.acked, res.err)
		}
	}
	if u := usageOf(t, s, r); u != (Usage{Up: 11, Down: 11}) {
		t.Fatalf("usage: %+v", u)
	}
}

// The ledger rows of a delivery are locked in increasing right order: held
// on the smallest one, the delivery holds none of the others. (Two
// deliveries locking in different orders could wait for each other in a
// cycle; the two-node test above shows that only when the timing happens.)
func TestLedgerRowsAreLockedInOneOrder(t *testing.T) {
	s, pool := fixture(t)
	names := make([]string, 12)
	for i := range names {
		names[i] = fmt.Sprint("r", i)
	}
	ids := rights(t, pool, names...)
	n := node(t, pool, "eu-1")
	smallest := slices.Min(ids)
	for _, id := range ids {
		if _, err := pool.Exec(testCtx(t), `INSERT INTO mimas.quota_ledger (entitlement_id) VALUES ($1)`, id); err != nil {
			t.Fatal(err)
		}
	}
	seq := int64(0)
	// Without the sort the order comes from Go's map iteration, which is
	// random but not uniform: the smallest right can come first in a round
	// by chance (in CI a mutant once survived three rounds). Twenty rounds
	// make that chance negligible.
	const rounds = 20
	for round := range rounds {
		hold, err := pool.Begin(testCtx(t))
		if err != nil {
			t.Fatal(err)
		}
		if _, err := hold.Exec(testCtx(t), `SELECT 1 FROM mimas.quota_ledger WHERE entitlement_id = $1 FOR UPDATE`, smallest); err != nil {
			t.Fatal(err)
		}
		var batches []Batch
		for _, id := range ids {
			seq++
			batches = append(batches, batch(seq, 1, id, KindUsage, 1, 1, int64(round+1), int64(round+1)))
		}
		done := make(chan error, 1)
		go func() { _, err := s.Ingest(context.Background(), nil, n, batches); done <- err }()
		deadline := time.Now().Add(5 * time.Second)
		for {
			var waiting bool
			if err := pool.QueryRow(testCtx(t), `SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database()
				AND wait_event_type = 'Lock' AND query LIKE '%quota_ledger%')`).Scan(&waiting); err != nil {
				t.Fatal(err)
			}
			if waiting {
				break
			}
			if time.Now().After(deadline) {
				t.Fatal("the delivery did not wait for the held ledger row")
			}
			time.Sleep(10 * time.Millisecond)
		}
		for _, id := range ids {
			if id == smallest {
				continue
			}
			probe, err := pool.Begin(testCtx(t))
			if err != nil {
				t.Fatal(err)
			}
			_, err = probe.Exec(testCtx(t), `SELECT 1 FROM mimas.quota_ledger WHERE entitlement_id = $1 FOR UPDATE NOWAIT`, id)
			_ = probe.Rollback(testCtx(t))
			if err != nil {
				_ = hold.Rollback(testCtx(t))
				<-done
				t.Fatalf("round %d: waiting for the smallest right, the delivery already holds another ledger row: %v", round, err)
			}
		}
		if err := hold.Commit(testCtx(t)); err != nil {
			t.Fatal(err)
		}
		if err := <-done; err != nil {
			t.Fatal(err)
		}
	}
	for _, id := range ids {
		if u := usageOf(t, s, id); u.Up != rounds {
			t.Fatalf("right %s: %+v", id, u)
		}
	}
}
