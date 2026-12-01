package entitlements

import (
	"context"
	"testing"
	"time"
)

// The right's row is locked before its version is compared. The parallel
// delivery test catches a missing lock only when the goroutines happen to
// interleave so (in CI the mutant once survived it); this test makes the
// interleaving certain: another transaction holds the row with a newer
// version, an event with a version between the two waits for it, and after
// the commit the event must be judged stale and change nothing.
func TestAnEventWaitingForTheRightIsComparedAfterTheLock(t *testing.T) {
	s, pool := fixture(t)
	if _, err := s.Apply(testCtx(t), event("e1", 1, StateActive)); err != nil {
		t.Fatal(err)
	}
	hold, err := pool.Begin(testCtx(t))
	if err != nil {
		t.Fatal(err)
	}
	defer hold.Rollback(context.Background())
	if _, err := hold.Exec(testCtx(t), `UPDATE mimas.entitlements SET version = 5, state = 'revoked'
		WHERE integration = 'billing' AND external_id = 'sub-1'`); err != nil {
		t.Fatal(err)
	}
	type outcome struct {
		r   Result
		err error
	}
	done := make(chan outcome, 1)
	go func() {
		r, err := s.Apply(context.Background(), event("e3", 3, StateActive))
		done <- outcome{r, err}
	}()
	deadline := time.Now().Add(5 * time.Second)
	for {
		var waiting bool
		if err := pool.QueryRow(testCtx(t), `SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database()
			AND wait_event_type = 'Lock' AND query LIKE '%mimas.entitlements%')`).Scan(&waiting); err != nil {
			t.Fatal(err)
		}
		if waiting {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("the event did not wait for the held right")
		}
		time.Sleep(10 * time.Millisecond)
	}
	if err := hold.Commit(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	got := <-done
	if got.err != nil || got.r.Event.Outcome != OutcomeStale {
		t.Fatalf("an event older than the committed version: %+v %v", got.r, got.err)
	}
	if right, _ := s.Get(testCtx(t), "billing", "sub-1"); right.Version != 5 || right.State != StateRevoked {
		t.Fatalf("a stale event widened access: %+v", right)
	}
}
