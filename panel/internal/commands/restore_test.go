package commands

import (
	"errors"
	"testing"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"

	"github.com/1mishots/mimas/panel/internal/audit"
)

// ADR-0024 п. 3: a backup is older than the nodes. A command queued or
// delivered in the copy may have been delivered and run after the copy was
// made, so restore finishes every open command as needs_check: it is never
// sent again and keeps its place until the node or an administrator
// establishes its outcome (ADR-0021 Н1).

const testRestoreID = "6f1c2b3a-4d5e-4f60-8a7b-9c0d1e2f3a4b"

func markRestored(t *testing.T, s *Store) int64 {
	t.Helper()
	var n int64
	if err := pgx.BeginFunc(testCtx(t), s.pool, func(tx pgx.Tx) error {
		var err error
		n, err = MarkRestored(testCtx(t), tx, testRestoreID)
		return err
	}); err != nil {
		t.Fatal(err)
	}
	return n
}

func TestARestoreLeavesEveryOpenCommandForACheck(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, pool, "a", KindPing)
	applied := ping(t, s, n, 1)
	if _, _, err := s.Poll(testCtx(t), n); err != nil {
		t.Fatal(err)
	}
	if err := s.Ack(testCtx(t), n, Ack{CommandID: applied.ID, Seq: 1, State: StateApplied}); err != nil {
		t.Fatal(err)
	}
	delivered := ping(t, s, n, 2)
	if _, _, err := s.Poll(testCtx(t), n); err != nil {
		t.Fatal(err)
	}
	queued := ping(t, s, n, 3)

	if got := markRestored(t, s); got != 2 {
		t.Fatalf("restore finished %d commands, want the 2 open ones", got)
	}
	if c := stored(t, s, n, 1); c.State != StateApplied || c.RestoreID != "" {
		t.Fatalf("a finished command was changed: %+v", c)
	}
	for _, c := range []Command{stored(t, s, n, 2), stored(t, s, n, 3)} {
		if c.State != StateNeedsCheck || c.FinishedAt == nil || c.RestoreID != testRestoreID || c.Reason == "" {
			t.Fatalf("an open command was not left for a check: %+v", c)
		}
	}
	if c := stored(t, s, n, 2); c.DeliveredAt == nil {
		t.Fatal("the delivery time from the copy was lost")
	}
	if c := stored(t, s, n, 3); c.DeliveredAt != nil {
		t.Fatal("a delivery time was made up for a command queued in the copy")
	}
	// Nothing is sent again; both wait for a check above the floor.
	d, err := s.Deliver(testCtx(t), nil, n, nil)
	if err != nil || len(d.Commands) != 0 || len(d.NeedsCheck) != 2 || d.Floor != 4 {
		t.Fatalf("delivery after a restore: %+v %v", d, err)
	}
	if again := markRestored(t, s); again != 0 {
		t.Fatalf("a second pass changed %d commands", again)
	}

	// The node reconciles the delivered one from its journal; an
	// administrator closes the one the restored panel never delivered.
	if err := s.Reconcile(testCtx(t), nil, n, Resolution{CommandID: delivered.ID, Seq: 2, State: StateApplied, Basis: BasisJournal}); err != nil {
		t.Fatal(err)
	}
	admin := audit.WithActor(testCtx(t), audit.Actor{Kind: audit.ActorAdmin, ID: "admin-1"})
	if err := s.Resolve(admin, n, Resolution{CommandID: queued.ID, Seq: 3, State: StateFailed, Basis: "the node journal has no seq 3", Reason: "restored from an old copy"}); err != nil {
		t.Fatal(err)
	}
	if c := stored(t, s, n, 3); c.State != StateFailed || c.DeliveredAt != nil || c.RestoreID != testRestoreID {
		t.Fatalf("closing a restored command: %+v", c)
	}
}

func TestOnlyARestoreFinishesAnUndeliveredCommandWithoutDelivery(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, pool, "a", KindPing)
	queued := ping(t, s, n, 1)
	for _, sql := range []string{
		// Without a restore an undelivered command never needs a check.
		`UPDATE mimas.commands SET state = 'needs_check', finished_at = now() WHERE id = $1`,
		// A restored command is finished: never queued or delivered again.
		`UPDATE mimas.commands SET restore_id = '` + testRestoreID + `' WHERE id = $1`,
		`UPDATE mimas.commands SET state = 'expired', finished_at = now(), restore_id = '` + testRestoreID + `' WHERE id = $1`,
	} {
		_, err := pool.Exec(testCtx(t), sql, queued.ID)
		var pgErr *pgconn.PgError
		if !errors.As(err, &pgErr) || pgErr.Code != "23514" {
			t.Fatalf("%s: want a check violation, got %v", sql, err)
		}
	}
	if _, err := pool.Exec(testCtx(t), `UPDATE mimas.commands SET state = 'needs_check', finished_at = now(), restore_id = $2 WHERE id = $1`,
		queued.ID, testRestoreID); err != nil {
		t.Fatalf("a restore could not leave a queued command for a check: %v", err)
	}
}
