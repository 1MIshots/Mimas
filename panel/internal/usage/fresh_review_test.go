package usage

import (
	"errors"
	"testing"
)

// Codex review of the chain #28-#33 (2026-12-01): the first part of a
// reading made the node fresh, and a right whose batch had not arrived yet
// showed a confirmed zero. A reading refreshes the node only when every
// batch up to its last one is stored, and only once.
func TestFreshnessWaitsForTheWholeReadingOnce(t *testing.T) {
	s, pool := fixture(t)
	ids := rights(t, pool, "alice", "bob")
	alice, bob := ids[0], ids[1]
	n := node(t, pool, "eu-1")
	reading := &Collection{ID: 1, Through: 2}
	// The first batch of a two-batch reading: not fresh.
	if acked, err := s.IngestCollected(testCtx(t), nil, n, []Batch{batch(1, 1, alice, KindUsage, 1, 1, 1, 1)}, reading); err != nil || acked != 1 {
		t.Fatalf("first part: %d %v", acked, err)
	}
	if r := report(t, s, bob); r.State == StateConfirmed {
		t.Fatalf("bob's batch is not stored yet: %+v", r)
	}
	// The last batch after a gap is not stored: still not fresh.
	if acked, err := s.IngestCollected(testCtx(t), nil, n, []Batch{batch(3, 1, bob, KindUsage, 9, 9, 9, 9)}, reading); err != nil || acked != 1 {
		t.Fatalf("after a gap: %d %v", acked, err)
	}
	if r := report(t, s, bob); r.State == StateConfirmed {
		t.Fatalf("not fresh after a gap: %+v", r)
	}
	// The rest of the reading: fresh, with bob's bytes.
	if acked, err := s.IngestCollected(testCtx(t), nil, n, []Batch{batch(2, 1, bob, KindUsage, 2, 3, 2, 3)}, reading); err != nil || acked != 2 {
		t.Fatalf("second part: %d %v", acked, err)
	}
	if r := report(t, s, bob); r.State != StateConfirmed || r.Up != 2 || r.Down != 3 {
		t.Fatalf("after the whole reading: %+v", r)
	}
	// The same reading again (a lost answer) does not refresh aged data.
	if _, err := pool.Exec(testCtx(t), `UPDATE mimas.usage_progress SET collected_at = now() - interval '1 hour' WHERE node_id = $1`, n); err != nil {
		t.Fatal(err)
	}
	if _, err := s.IngestCollected(testCtx(t), nil, n, []Batch{batch(2, 1, bob, KindUsage, 2, 3, 2, 3)}, reading); err != nil {
		t.Fatal(err)
	}
	if r := report(t, s, bob); r.State != StateStale {
		t.Fatalf("the same reading refreshed the data again: %+v", r)
	}
	// A new reading without batches is an honest confirmed zero.
	if _, err := s.IngestCollected(testCtx(t), nil, n, nil, &Collection{ID: 2, Through: 2}); err != nil {
		t.Fatal(err)
	}
	if r := report(t, s, bob); r.State != StateConfirmed || r.Up != 2 {
		t.Fatalf("after a reading without changes: %+v", r)
	}
	for _, bad := range []*Collection{{ID: 0, Through: 1}, {ID: 3, Through: -1}} {
		if _, err := s.IngestCollected(testCtx(t), nil, n, nil, bad); !errors.Is(err, ErrInvalid) {
			t.Fatalf("%+v: %v", bad, err)
		}
	}
}
