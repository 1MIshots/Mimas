package commands

import (
	"context"
	"errors"
	"testing"
	"time"
)

// ADR-0021 (R19): history cleanup removes only commands with a known
// outcome, older than the retention and beyond the last N of a node; it
// never touches waiting, delivered or needs_check commands, never reuses a
// number, does not hold the node row, and is audited.

// finish delivers c and finishes it as state, then ages it by age.
func finish(t *testing.T, s *Store, nodeID string, c Command, state string, age time.Duration) {
	t.Helper()
	if _, _, err := s.Poll(testCtx(t), nodeID); err != nil {
		t.Fatal(err)
	}
	if err := s.Ack(testCtx(t), nodeID, Ack{CommandID: c.ID, Seq: c.Seq, State: state}); err != nil {
		t.Fatal(err)
	}
	if _, err := s.pool.Exec(testCtx(t), `UPDATE mimas.commands SET finished_at = finished_at - $2::interval WHERE id = $1`,
		c.ID, interval(age)); err != nil {
		t.Fatal(err)
	}
}

func seqs(t *testing.T, s *Store, nodeID string) []int64 {
	t.Helper()
	list, err := s.List(testCtx(t), nodeID, 0, 1000)
	if err != nil {
		t.Fatal(err)
	}
	var out []int64
	for _, c := range list {
		out = append(out, c.Seq)
	}
	return out
}

func TestPurgeRemovesOnlyOldCommandsWithAKnownOutcome(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, pool, "a", KindPing)
	old := 40 * 24 * time.Hour
	var cs []Command
	for i := 1; i <= 7; i++ {
		cs = append(cs, ping(t, s, n, i))
	}
	finish(t, s, n, cs[0], StateApplied, old)       // 1: removed
	finish(t, s, n, cs[1], StateFailed, old)        // 2: removed
	finish(t, s, n, cs[2], StateNeedsCheck, old)    // 3: kept until reconciled
	finish(t, s, n, cs[3], StateApplied, time.Hour) // 4: too young
	// 5 delivered, 6 and 7 queued: unfinished, kept whatever their age.
	if _, err := pool.Exec(testCtx(t), `UPDATE mimas.commands SET created_at = created_at - interval '40 days',
		deadline = deadline - interval '40 days' + interval '1 hour' WHERE node_id = $1 AND seq >= 5`, n); err != nil {
		t.Fatal(err)
	}
	p := Retention{Age: 30 * 24 * time.Hour, KeepLast: 0, Batch: 1}
	deleted, err := s.Purge(testCtx(t), p)
	if err != nil || deleted != 2 {
		t.Fatalf("purge: %d %v", deleted, err)
	}
	if got := seqs(t, s, n); len(got) != 5 || got[0] != 3 || got[4] != 7 {
		t.Fatalf("left: %v", got)
	}
	// Numbers go on; an acknowledgement of a removed command changes nothing.
	if c := ping(t, s, n, 8); c.Seq != 8 {
		t.Fatalf("after purge the next command is seq %d", c.Seq)
	}
	if err := s.Ack(testCtx(t), n, Ack{CommandID: cs[0].ID, Seq: 1, State: StateApplied}); !errors.Is(err, ErrNotFound) {
		t.Fatalf("acknowledgement of a removed command: %v", err)
	}
	var audited int
	if err := pool.QueryRow(testCtx(t), `SELECT coalesce(sum((details->>'count')::int), 0) FROM mimas.audit_events
		WHERE action = 'command.purge' AND target_id = $1`, n).Scan(&audited); err != nil || audited != 2 {
		t.Fatalf("audited removals: %d %v", audited, err)
	}
}

func TestPurgeKeepsTheLastCommandsOfANode(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, pool, "a", KindPing)
	other := node(t, s, pool, "b", KindPing)
	for _, id := range []string{n, other} {
		for i := 1; i <= 5; i++ {
			finish(t, s, id, ping(t, s, id, i), StateApplied, 40*24*time.Hour)
		}
	}
	deleted, err := s.Purge(testCtx(t), Retention{Age: 30 * 24 * time.Hour, KeepLast: 2, Batch: 2})
	if err != nil || deleted != 6 {
		t.Fatalf("purge: %d %v", deleted, err)
	}
	for _, id := range []string{n, other} {
		if got := seqs(t, s, id); len(got) != 2 || got[0] != 4 || got[1] != 5 {
			t.Fatalf("node %s left %v", id, got)
		}
	}
	// A second pass finds nothing more.
	if deleted, err := s.Purge(testCtx(t), Retention{Age: 30 * 24 * time.Hour, KeepLast: 2, Batch: 2}); err != nil || deleted != 0 {
		t.Fatalf("second purge: %d %v", deleted, err)
	}
}

// The purge never waits for the node row: queuing (which holds it) and
// cleanup do not block each other.
func TestPurgeDoesNotWaitForTheNodeRow(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, pool, "a", KindPing)
	finish(t, s, n, ping(t, s, n, 1), StateApplied, 40*24*time.Hour)
	hold, err := pool.Begin(testCtx(t))
	if err != nil {
		t.Fatal(err)
	}
	defer hold.Rollback(context.Background())
	if _, err := hold.Exec(testCtx(t), `SELECT 1 FROM mimas.nodes WHERE id = $1 FOR UPDATE`, n); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(testCtx(t), 3*time.Second)
	defer cancel()
	if deleted, err := s.Purge(ctx, Retention{Age: 30 * 24 * time.Hour, KeepLast: 0, Batch: 10}); err != nil || deleted != 1 {
		t.Fatalf("purge while the node row is held: %d %v", deleted, err)
	}
}

func TestRetentionIsChecked(t *testing.T) {
	s, _ := fixture(t)
	for _, r := range []Retention{{Age: 0, KeepLast: 1, Batch: 1}, {Age: time.Hour, KeepLast: -1, Batch: 1}, {Age: time.Hour, KeepLast: 1, Batch: 0}} {
		if _, err := s.Purge(testCtx(t), r); !errors.Is(err, ErrInvalid) {
			t.Errorf("%+v: %v", r, err)
		}
	}
	if DefaultRetention.Age != 30*24*time.Hour || DefaultRetention.KeepLast != 1000 {
		t.Fatalf("default retention: %+v", DefaultRetention)
	}
}
