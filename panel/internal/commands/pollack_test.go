package commands

import (
	"context"
	"testing"
	"time"
)

// Codex review of PR #25 (2026-11-30): Poll read unfinished rows without a
// lock and then set them delivered; an ACK committing in between made the
// update hit the commands_finished check (SQLSTATE 23514, a 500 for the
// node). An ACK-equivalent transaction is held uncommitted while Poll waits
// for the row; after the commit Poll must succeed and not return the
// finished command.
func TestPollDoesNotFailWhenAnAckCommitsDuringDelivery(t *testing.T) {
	s, pool := fixture(t)
	ctx := testCtx(t)
	id := node(t, s, pool, "review-race", KindPing)
	cmd := ping(t, s, id, 1)
	if _, _, err := s.Poll(ctx, id); err != nil {
		t.Fatal(err)
	}
	ack, err := pool.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer ack.Rollback(context.Background())
	// Same final-state transition as Store.Ack; keep it uncommitted.
	if _, err := ack.Exec(ctx, `UPDATE mimas.commands SET state = 'applied', finished_at = now(), reason = nullif('', '') WHERE id = $1`, cmd.ID); err != nil {
		t.Fatal(err)
	}
	type result struct {
		commands []Command
		err      error
	}
	done := make(chan result, 1)
	go func() { rows, _, err := s.Poll(ctx, id); done <- result{rows, err} }()
	deadline := time.Now().Add(3 * time.Second)
	for {
		var waiting bool
		if err := pool.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock' AND query LIKE '%mimas.commands%')`).Scan(&waiting); err != nil {
			t.Fatal(err)
		}
		if waiting {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("Poll did not reach a lock wait on the command row")
		}
		time.Sleep(10 * time.Millisecond)
	}
	if err := ack.Commit(ctx); err != nil {
		t.Fatal(err)
	}
	polled := <-done
	if polled.err != nil {
		t.Fatalf("a valid concurrent ACK made Poll fail: %v", polled.err)
	}
	for _, row := range polled.commands {
		if row.ID == cmd.ID {
			t.Fatal("Poll returned a command finalized by a committed ACK")
		}
	}
	stored, err := s.List(ctx, id, 0, 1000)
	if err != nil || len(stored) != 1 || stored[0].State != StateApplied {
		t.Fatalf("final command state was lost: %v %+v", err, stored)
	}
}
