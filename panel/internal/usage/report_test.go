package usage

import (
	"testing"
	"time"
)

// Codex upstream review 2026-11-30 (§8.1, MIM-UX-001): reading the usage of
// a right tells apart no reports yet, a confirmed zero, stale data and an
// uncertain tail. Only reading; the ledger arithmetic is unchanged.

func report(t *testing.T, s *Store, right string) Report {
	t.Helper()
	r, err := s.Report(testCtx(t), right)
	if err != nil {
		t.Fatal(err)
	}
	return r
}

func TestUsageStatesAreToldApart(t *testing.T) {
	s, pool := fixture(t)
	ids := rights(t, pool, "alice", "bob")
	alice, bob := ids[0], ids[1]
	n1, n2 := node(t, pool, "eu-1"), node(t, pool, "eu-2")

	// Nothing delivered by any node serving the rights.
	if r := report(t, s, alice); r.State != StateNoReports || r.Up != 0 || r.LastReportAt != nil {
		t.Fatalf("before any report: %+v", r)
	}
	// Both nodes deliver, alice moved bytes on n1, bob nothing anywhere: a
	// confirmed zero, not "no reports".
	if _, err := s.IngestCollected(testCtx(t), nil, n1, []Batch{batch(1, 1, alice, KindUsage, 5, 6, 5, 6)}, &Collection{ID: 1, Through: 1}); err != nil {
		t.Fatal(err)
	}
	if _, err := s.IngestCollected(testCtx(t), nil, n2, nil, &Collection{ID: 1, Through: 0}); err != nil {
		t.Fatal(err)
	}
	if r := report(t, s, alice); r.State != StateConfirmed || r.Up != 5 || r.Down != 6 || r.LastReportAt == nil {
		t.Fatalf("alice: %+v", r)
	}
	if r := report(t, s, bob); r.State != StateConfirmed || r.Up != 0 || r.Down != 0 || len(r.StaleNodes) != 0 {
		t.Fatalf("bob, a confirmed zero: %+v", r)
	}
	// n2 falls silent beyond the freshness limit: stale, and named.
	if _, err := pool.Exec(testCtx(t), `UPDATE mimas.usage_progress SET collected_at = now() - interval '1 hour' WHERE node_id = $1`, n2); err != nil {
		t.Fatal(err)
	}
	if r := report(t, s, bob); r.State != StateStale || len(r.StaleNodes) != 1 || r.StaleNodes[0] != n2 {
		t.Fatalf("bob with a silent node: %+v", r)
	}
	// A lost tail outranks the rest: the bytes are unknown.
	if _, err := s.IngestCollected(testCtx(t), nil, n1, []Batch{batch(2, 1, alice, KindLost, 0, 0, 5, 6)}, &Collection{ID: 2, Through: 2}); err != nil {
		t.Fatal(err)
	}
	if r := report(t, s, alice); r.State != StateUncertain || !r.Uncertain || r.Up != 5 {
		t.Fatalf("alice with a lost tail: %+v", r)
	}
	// A node that serves the right but never delivered: stale, not zero.
	n3 := node(t, pool, "eu-3")
	if r := report(t, s, bob); r.State != StateStale || len(r.StaleNodes) != 2 {
		t.Fatalf("bob with a node that never reported: %+v", r)
	}
	_ = n3
	// The freshness limit is a setting of the store.
	s.StaleAfter = 2 * time.Hour
	if _, err := s.IngestCollected(testCtx(t), nil, n3, nil, &Collection{ID: 1, Through: 0}); err != nil {
		t.Fatal(err)
	}
	if r := report(t, s, bob); r.State != StateConfirmed {
		t.Fatalf("bob within a longer limit: %+v", r)
	}
}

// ADR-0021 У1: only a delivery after a successful reading of the engine
// counters refreshes the usage of a node. An empty delivery without it (or
// after a failed reading) does not, and neither does a repeat of old batches.
func TestOnlyACollectedDeliveryIsFresh(t *testing.T) {
	s, pool := fixture(t)
	bob := rights(t, pool, "bob")[0]
	n := node(t, pool, "eu-1")
	if _, err := s.Ingest(testCtx(t), nil, n, nil); err != nil {
		t.Fatal(err)
	}
	if r := report(t, s, bob); r.State != StateNoReports || r.LastReportAt != nil {
		t.Fatalf("an empty delivery without a reading: %+v", r)
	}
	if _, err := s.IngestCollected(testCtx(t), nil, n, nil, &Collection{ID: 1, Through: 0}); err != nil {
		t.Fatal(err)
	}
	if r := report(t, s, bob); r.State != StateConfirmed || r.LastReportAt == nil {
		t.Fatalf("after a reading: %+v", r)
	}
	// The data ages; a delivery without a reading does not refresh it.
	if _, err := pool.Exec(testCtx(t), `UPDATE mimas.usage_progress SET collected_at = now() - interval '1 hour' WHERE node_id = $1`, n); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Ingest(testCtx(t), nil, n, nil); err != nil {
		t.Fatal(err)
	}
	if r := report(t, s, bob); r.State != StateStale {
		t.Fatalf("an empty delivery without a reading refreshed stale data: %+v", r)
	}
}
