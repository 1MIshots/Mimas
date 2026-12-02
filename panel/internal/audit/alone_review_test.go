package audit

import (
	"context"
	"testing"
	"time"
)

// Codex review of the chain #28-#33 (2026-12-01), its reproduction adapted:
// Record took a pool too, and then its order lock ended with its own
// statement, before the insert committed. A record that got id 1 and
// committed after id 2 was skipped by a reader that had already paged past
// 2. A record without a change of its own now goes through RecordAlone,
// which holds the lock to its commit; Record takes only a transaction.
//
// A trigger stops the insert of review.slow after the record took the lock
// and its id; review.fast must then wait, and no reader sees it first.
func TestARecordAloneCannotBePassedByALaterOne(t *testing.T) {
	s, pool, owner := fixtureWithOwner(t)
	ctx := testCtx(t)
	hold, err := pool.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer hold.Rollback(context.Background())
	if _, err := hold.Exec(ctx, `SELECT pg_advisory_xact_lock(882100432)`); err != nil {
		t.Fatal(err)
	}
	// The test trigger is schema, so the owner creates it (ADR-0025).
	if _, err := owner.Exec(ctx, `CREATE FUNCTION mimas.review_pause_insert() RETURNS trigger LANGUAGE plpgsql AS $$
		BEGIN
			IF NEW.action = 'review.slow' THEN PERFORM pg_advisory_xact_lock(882100432); END IF;
			RETURN NEW;
		END; $$;
		CREATE TRIGGER review_pause BEFORE INSERT ON mimas.audit_events FOR EACH ROW EXECUTE FUNCTION mimas.review_pause_insert();`); err != nil {
		t.Fatal(err)
	}
	slow := make(chan error, 1)
	go func() { slow <- RecordAlone(context.Background(), pool, Event{Action: "review.slow"}) }()
	deadline := time.Now().Add(5 * time.Second)
	for {
		var waiting bool
		if err := pool.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database()
			AND wait_event_type = 'Lock' AND query LIKE 'INSERT INTO mimas.audit_events%')`).Scan(&waiting); err != nil {
			t.Fatal(err)
		}
		if waiting {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("the slow insert did not wait")
		}
		time.Sleep(10 * time.Millisecond)
	}
	fast := make(chan error, 1)
	go func() { fast <- RecordAlone(context.Background(), pool, Event{Action: "review.fast"}) }()
	select {
	case err := <-fast:
		t.Fatalf("a later record committed while an earlier one was not committed: %v", err)
	case <-time.After(500 * time.Millisecond):
	}
	if visible, err := s.List(ctx, Filter{}, 0, 10); err != nil || len(visible) != 0 {
		t.Fatalf("visible while the first record is not committed: %+v %v", visible, err)
	}
	if err := hold.Commit(ctx); err != nil {
		t.Fatal(err)
	}
	if err := <-slow; err != nil {
		t.Fatal(err)
	}
	if err := <-fast; err != nil {
		t.Fatal(err)
	}
	all, err := s.List(ctx, Filter{}, 0, 10)
	if err != nil || len(all) != 2 || all[0].Action != "review.slow" || all[1].Action != "review.fast" {
		t.Fatalf("records: %+v %v", all, err)
	}
}
