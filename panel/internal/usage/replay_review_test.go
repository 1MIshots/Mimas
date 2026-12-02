package usage

import (
	"testing"

	"github.com/jackc/pgx/v5/pgxpool"
)

// Codex follow-up of the chain #28-#33 (2026-12-02): the panel refused only
// the reading that last refreshed the node, so an older reading delivered
// after a newer one (a delayed retry) made aged usage confirmed again and
// moved collected_id back. Only a newer reading refreshes, and only once its
// last batch is stored.

func collectedID(t *testing.T, pool *pgxpool.Pool, node string) int64 {
	t.Helper()
	var id int64
	if err := pool.QueryRow(testCtx(t), `SELECT collected_id FROM mimas.usage_progress WHERE node_id = $1`, node).Scan(&id); err != nil {
		t.Fatal(err)
	}
	return id
}

func age(t *testing.T, pool *pgxpool.Pool, node string) {
	t.Helper()
	if _, err := pool.Exec(testCtx(t), `UPDATE mimas.usage_progress SET collected_at = now() - interval '1 hour' WHERE node_id = $1`, node); err != nil {
		t.Fatal(err)
	}
}

// The reproduction from the Codex follow-up, as it was handed over.
func TestCodexReviewOldCollectionAfterNewerDoesNotRefresh(t *testing.T) {
	s, pool := fixture(t)
	bob := rights(t, pool, "bob")[0]
	n := node(t, pool, "review-node")
	for _, id := range []int64{1, 2} {
		if _, err := s.IngestCollected(testCtx(t), nil, n, nil, &Collection{ID: id, Through: 0}); err != nil {
			t.Fatal(err)
		}
	}
	age(t, pool, n)
	before := report(t, s, bob)
	if before.State != StateStale {
		t.Fatalf("fixture state=%s", before.State)
	}
	if _, err := s.IngestCollected(testCtx(t), nil, n, nil, &Collection{ID: 1, Through: 0}); err != nil {
		t.Fatal(err)
	}
	after := report(t, s, bob)
	seen := collectedID(t, pool, n)
	t.Logf("before=%s after=%s stored collection=%d", before.State, after.State, seen)
	if after.State != StateStale || seen != 2 {
		t.Fatal("old collection replay refreshed stale usage and regressed collection id")
	}
}

// Readings 1 -> 2 -> 1 -> 2, then a newer reading that arrives in parts.
func TestAnOlderOrRepeatedReadingNeverRefreshesOrRewinds(t *testing.T) {
	s, pool := fixture(t)
	bob := rights(t, pool, "bob")[0]
	n := node(t, pool, "eu-1")
	ingest := func(step string, batches []Batch, c *Collection, wantAcked int64) {
		t.Helper()
		if acked, err := s.IngestCollected(testCtx(t), nil, n, batches, c); err != nil || acked != wantAcked {
			t.Fatalf("%s: acked %d, %v", step, acked, err)
		}
	}
	expect := func(step, state string, id int64) {
		t.Helper()
		if r := report(t, s, bob); r.State != state {
			t.Fatalf("%s: state %s, want %s (%+v)", step, r.State, state, r)
		}
		if got := collectedID(t, pool, n); got != id {
			t.Fatalf("%s: collected_id %d, want %d", step, got, id)
		}
	}
	ingest("reading 1", nil, &Collection{ID: 1, Through: 0}, 0)
	expect("reading 1", StateConfirmed, 1)
	ingest("reading 2", nil, &Collection{ID: 2, Through: 0}, 0)
	expect("reading 2", StateConfirmed, 2)
	age(t, pool, n)
	ingest("reading 1 again", nil, &Collection{ID: 1, Through: 0}, 0)
	expect("reading 1 again", StateStale, 2)
	ingest("reading 2 again", nil, &Collection{ID: 2, Through: 0}, 0)
	expect("reading 2 again", StateStale, 2)
	// A newer reading still refreshes only once its last batch is stored:
	// the mark alone, before the batch, changes nothing.
	ingest("reading 3 without its batch", nil, &Collection{ID: 3, Through: 1}, 0)
	expect("reading 3 without its batch", StateStale, 2)
	ingest("reading 3 whole", []Batch{batch(1, 1, bob, KindUsage, 4, 5, 4, 5)}, &Collection{ID: 3, Through: 1}, 1)
	expect("reading 3 whole", StateConfirmed, 3)
	if r := report(t, s, bob); r.Up != 4 || r.Down != 5 {
		t.Fatalf("bob's bytes: %+v", r)
	}
}
