package commands

import (
	"context"
	"encoding/json"
	"errors"
	"sync"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/audit"
)

// ADR-0021 Н1, Н2 (accepted by the owner 2026-12-01 with conditions): a
// command not delivered by its deadline is expired; one delivered and not
// acknowledged by then needs a check. Expiry and delivery are decided under
// the same row locks, so a command is never both expired and sent. A
// needs_check command keeps its place in the queue until the node
// reconciles it from its journal or an administrator closes it by hand;
// closing it repeats nothing and grants nothing.

// overdue moves the deadline of c into the past.
func overdue(t *testing.T, pool *pgxpool.Pool, c Command) {
	t.Helper()
	if _, err := pool.Exec(testCtx(t), `UPDATE mimas.commands SET deadline = now() - interval '1 second',
		created_at = least(created_at, now() - interval '2 seconds') WHERE id = $1`, c.ID); err != nil {
		t.Fatal(err)
	}
}

func stored(t *testing.T, s *Store, nodeID string, seq int64) Command {
	t.Helper()
	list, err := s.List(testCtx(t), nodeID, seq-1, 1)
	if err != nil || len(list) != 1 || list[0].Seq != seq {
		t.Fatalf("command %d: %v %+v", seq, err, list)
	}
	return list[0]
}

// waitForLock waits until another session waits for a row lock on commands.
func waitForLock(t *testing.T, pool *pgxpool.Pool) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for {
		var waiting bool
		if err := pool.QueryRow(testCtx(t), `SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database()
			AND wait_event_type = 'Lock' AND query LIKE '%mimas.commands%')`).Scan(&waiting); err != nil {
			t.Fatal(err)
		}
		if waiting {
			return
		}
		if time.Now().After(deadline) {
			t.Fatal("no session waits for a command row")
		}
		time.Sleep(10 * time.Millisecond)
	}
}

// unblock returns the channel a paused transaction waits on; it is closed
// at the end of the test at the latest, so that a failed test does not
// leave a transaction holding its locks.
func unblock(t *testing.T) chan struct{} {
	release := make(chan struct{})
	var once sync.Once
	t.Cleanup(func() { once.Do(func() { close(release) }) })
	return release
}

func auditCount(t *testing.T, pool *pgxpool.Pool, action, actorKind string) int {
	t.Helper()
	var n int
	if err := pool.QueryRow(testCtx(t), `SELECT count(*) FROM mimas.audit_events WHERE action = $1 AND actor_kind = $2`,
		action, actorKind).Scan(&n); err != nil {
		t.Fatal(err)
	}
	return n
}

func TestAnOverdueCommandIsExpiredAndNeverSent(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, pool, "a", KindPing)
	c := ping(t, s, n, 1)
	overdue(t, pool, c)
	// No background job ran: delivery itself finishes the overdue command.
	d, err := s.Deliver(testCtx(t), nil, n, nil)
	if err != nil || len(d.Commands) != 0 {
		t.Fatalf("delivery of an overdue command: %+v %v", d.Commands, err)
	}
	got := stored(t, s, n, 1)
	if got.State != StateExpired || got.DeliveredAt != nil || got.DeliveryCount != 0 || got.FinishedAt == nil {
		t.Fatalf("overdue command: %+v", got)
	}
	if d.Floor != 2 || len(d.NeedsCheck) != 0 {
		t.Fatalf("floor %d, needs check %v", d.Floor, d.NeedsCheck)
	}
	// The outcome is known and final: the node's late result is refused.
	if err := s.Ack(testCtx(t), n, Ack{CommandID: c.ID, Seq: 1, State: StateApplied}); !errors.Is(err, ErrNotDelivered) && !errors.Is(err, ErrConflict) {
		t.Fatalf("result for an expired command: %v", err)
	}
	if got := stored(t, s, n, 1); got.State != StateExpired {
		t.Fatalf("after a late result: %s", got.State)
	}
	if auditCount(t, pool, "command.expire", audit.ActorSystem) != 1 {
		t.Fatal("expiry is not audited as the system's")
	}
}

func TestADeliveredCommandWithoutAResultNeedsACheck(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, pool, "a", KindPing)
	c := ping(t, s, n, 1)
	if _, _, err := s.Poll(testCtx(t), n); err != nil {
		t.Fatal(err)
	}
	overdue(t, pool, c)
	if err := s.ExpireDue(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	got := stored(t, s, n, 1)
	if got.State != StateNeedsCheck || got.DeliveredAt == nil || got.Resolution != nil {
		t.Fatalf("delivered overdue command: %+v", got)
	}
	// It is never sent again, and it is listed for a check.
	d, err := s.Deliver(testCtx(t), nil, n, nil)
	if err != nil || len(d.Commands) != 0 || len(d.NeedsCheck) != 1 || d.NeedsCheck[0].ID != c.ID {
		t.Fatalf("after expiry: %+v %v", d, err)
	}
	// A late acknowledgement is not taken as the outcome: the node reconciles.
	if err := s.Ack(testCtx(t), n, Ack{CommandID: c.ID, Seq: 1, State: StateApplied}); !errors.Is(err, ErrConflict) {
		t.Fatalf("late acknowledgement: %v", err)
	}
	if got := stored(t, s, n, 1); got.State != StateNeedsCheck {
		t.Fatalf("after a late acknowledgement: %s", got.State)
	}
}

// A delivery holds the row (delivered, not committed) when the deadline
// passes; the expiry waits for it and, reading the row as the delivery left
// it, records needs_check: the node may have the command.
func TestExpiryWaitsForADeliveryAndSeesItDelivered(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, pool, "a", KindPing)
	c, err := s.Enqueue(testCtx(t), n, KindPing, json.RawMessage(`{"n":1}`), 1500*time.Millisecond)
	if err != nil {
		t.Fatal(err)
	}
	held, release := make(chan struct{}), unblock(t)
	s.pause = func(_ context.Context, _ pgx.Tx, stage string) {
		if stage != "delivered" {
			return
		}
		// The deadline passes while the delivery is not committed yet.
		time.Sleep(time.Until(c.Deadline) + 200*time.Millisecond)
		close(held)
		<-release
	}
	delivered := make(chan Delivery, 1)
	go func() {
		d, err := s.Deliver(context.Background(), nil, n, nil)
		if err != nil {
			t.Error(err)
		}
		delivered <- d
	}()
	<-held
	expired := make(chan error, 1)
	go func() { expired <- s.ExpireDue(context.Background()) }()
	waitForLock(t, pool)
	release <- struct{}{}
	if d := <-delivered; len(d.Commands) != 1 || d.Commands[0].ID != c.ID {
		t.Fatalf("the delivery sent %+v", d.Commands)
	}
	if err := <-expired; err != nil {
		t.Fatal(err)
	}
	if got := stored(t, s, n, 1); got.State != StateNeedsCheck || got.DeliveredAt == nil {
		t.Fatalf("a delivered command expired as %+v", got)
	}
}

// The expiry holds the row (expired, not committed); a delivery waits for
// it and, after the commit, does not send the command.
func TestDeliveryWaitsForAnExpiryAndDoesNotSend(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, pool, "a", KindPing)
	c := ping(t, s, n, 1)
	overdue(t, pool, c)
	held, release := make(chan struct{}), unblock(t)
	s.pause = func(_ context.Context, _ pgx.Tx, stage string) {
		if stage == "expired" {
			close(held)
			<-release
		}
	}
	expired := make(chan error, 1)
	go func() { expired <- s.ExpireDue(context.Background()) }()
	<-held
	delivered := make(chan Delivery, 1)
	go func() {
		d, err := s.Deliver(context.Background(), nil, n, nil)
		if err != nil {
			t.Error(err)
		}
		delivered <- d
	}()
	waitForLock(t, pool)
	release <- struct{}{}
	if err := <-expired; err != nil {
		t.Fatal(err)
	}
	if d := <-delivered; len(d.Commands) != 0 {
		t.Fatalf("an expired command was sent: %+v", d.Commands)
	}
	if got := stored(t, s, n, 1); got.State != StateExpired || got.DeliveredAt != nil {
		t.Fatalf("after expiry and delivery: %+v", got)
	}
}

// An acknowledgement that arrives while the expiry holds the row is refused
// after it: the command needs a check. One committed first is kept.
func TestALateAcknowledgementRacingTheExpiry(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, pool, "a", KindPing)
	late, early := ping(t, s, n, 1), ping(t, s, n, 2)
	if _, _, err := s.Poll(testCtx(t), n); err != nil {
		t.Fatal(err)
	}
	if err := s.Ack(testCtx(t), n, Ack{CommandID: early.ID, Seq: 2, State: StateApplied}); err != nil {
		t.Fatal(err)
	}
	overdue(t, pool, late)
	overdue(t, pool, early)
	held, release := make(chan struct{}), unblock(t)
	s.pause = func(_ context.Context, _ pgx.Tx, stage string) {
		if stage == "expired" {
			close(held)
			<-release
		}
	}
	expired := make(chan error, 1)
	go func() { expired <- s.ExpireDue(context.Background()) }()
	<-held
	acked := make(chan error, 1)
	go func() { acked <- s.Ack(context.Background(), n, Ack{CommandID: late.ID, Seq: 1, State: StateApplied}) }()
	waitForLock(t, pool)
	release <- struct{}{}
	if err := <-expired; err != nil {
		t.Fatal(err)
	}
	if err := <-acked; !errors.Is(err, ErrConflict) {
		t.Fatalf("acknowledgement after the expiry: %v", err)
	}
	if got := stored(t, s, n, 1); got.State != StateNeedsCheck {
		t.Fatalf("late command: %s", got.State)
	}
	if got := stored(t, s, n, 2); got.State != StateApplied {
		t.Fatalf("command acknowledged in time: %s", got.State)
	}
}

func TestANeedsCheckCommandKeepsItsPlaceInTheQueue(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, pool, "a", KindPing)
	defer func(old int) { MaxBacklog = old }(MaxBacklog)
	MaxBacklog = 2
	first, second := ping(t, s, n, 1), ping(t, s, n, 2)
	if _, _, err := s.Poll(testCtx(t), n); err != nil {
		t.Fatal(err)
	}
	overdue(t, pool, first)
	overdue(t, pool, second)
	if err := s.ExpireDue(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	// Both wait for a check: the queue is still full.
	if _, err := s.Enqueue(testCtx(t), n, KindPing, json.RawMessage(`{"n":3}`), time.Hour); !errors.Is(err, ErrBacklog) {
		t.Fatalf("queue with two commands waiting for a check: %v", err)
	}
	if err := s.Reconcile(testCtx(t), nil, n, Resolution{CommandID: first.ID, Seq: 1, State: StateApplied, Basis: BasisJournal}); err != nil {
		t.Fatal(err)
	}
	if c, err := s.Enqueue(testCtx(t), n, KindPing, json.RawMessage(`{"n":3}`), time.Hour); err != nil || c.Seq != 3 {
		t.Fatalf("after one reconciled: %+v %v", c, err)
	}
	// An expired command frees its place: its outcome is known.
	third := stored(t, s, n, 3)
	overdue(t, pool, third)
	if err := s.ExpireDue(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Enqueue(testCtx(t), n, KindPing, json.RawMessage(`{"n":4}`), time.Hour); err != nil {
		t.Fatalf("after one expired: %v", err)
	}
}

func TestANodeReconcilesOnlyFromItsJournal(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, pool, "a", KindPing)
	other := node(t, s, pool, "b", KindPing)
	c, open := ping(t, s, n, 1), ping(t, s, n, 2)
	if _, _, err := s.Poll(testCtx(t), n); err != nil {
		t.Fatal(err)
	}
	overdue(t, pool, c)
	if err := s.ExpireDue(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	r := Resolution{CommandID: c.ID, Seq: 1, State: StateApplied, Basis: BasisJournal}
	for _, bad := range []Resolution{
		{CommandID: c.ID, Seq: 1, State: StateApplied, Basis: "guess"},
		{CommandID: c.ID, Seq: 1, State: StateApplied},
		{CommandID: c.ID, Seq: 1, State: StateNeedsCheck, Basis: BasisJournal},
		{CommandID: c.ID, Seq: 1, State: StateExpired, Basis: BasisJournal},
	} {
		if err := s.Reconcile(testCtx(t), nil, n, bad); !errors.Is(err, ErrInvalid) {
			t.Errorf("%+v: %v", bad, err)
		}
	}
	if err := s.Reconcile(testCtx(t), nil, other, r); !errors.Is(err, ErrForbidden) {
		t.Fatalf("another node: %v", err)
	}
	if err := s.Reconcile(testCtx(t), nil, n, Resolution{CommandID: c.ID, Seq: 2, State: StateApplied, Basis: BasisJournal}); !errors.Is(err, ErrConflict) {
		t.Fatalf("wrong seq: %v", err)
	}
	// A command not waiting for a check is not reconciled: it is acknowledged.
	if err := s.Reconcile(testCtx(t), nil, n, Resolution{CommandID: open.ID, Seq: 2, State: StateApplied, Basis: BasisJournal}); !errors.Is(err, ErrConflict) {
		t.Fatalf("a delivered command: %v", err)
	}
	if got := stored(t, s, n, 1); got.State != StateNeedsCheck || got.Resolution != nil {
		t.Fatalf("refused reconciliations changed the command: %+v", got)
	}
	if err := s.Reconcile(testCtx(t), nil, n, r); err != nil {
		t.Fatal(err)
	}
	got := stored(t, s, n, 1)
	if got.State != StateApplied || got.Resolution == nil || got.Resolution.ByKind != ResolvedByNode || got.Resolution.By != n ||
		got.Resolution.Basis != BasisJournal {
		t.Fatalf("reconciled: %+v %+v", got, got.Resolution)
	}
	// The same outcome again changes nothing; another one is a conflict.
	if err := s.Reconcile(testCtx(t), nil, n, r); err != nil {
		t.Fatalf("the same reconciliation again: %v", err)
	}
	if err := s.Reconcile(testCtx(t), nil, n, Resolution{CommandID: c.ID, Seq: 1, State: StateFailed, Basis: BasisJournal}); !errors.Is(err, ErrConflict) {
		t.Fatalf("another outcome: %v", err)
	}
	var reconciled int
	if err := pool.QueryRow(testCtx(t), `SELECT count(*) FROM mimas.audit_events WHERE action = 'command.reconcile'
		AND target_id = $1 AND outcome = 'applied' AND details->>'resolved_by_kind' = 'node'`, c.ID).Scan(&reconciled); err != nil || reconciled != 1 {
		t.Fatalf("audited reconciliations: %d %v", reconciled, err)
	}
}

func TestAnAdministratorClosesByHandWithoutRerunning(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, pool, "a", KindPing)
	c := ping(t, s, n, 1)
	if _, _, err := s.Poll(testCtx(t), n); err != nil {
		t.Fatal(err)
	}
	overdue(t, pool, c)
	if err := s.ExpireDue(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	r := Resolution{CommandID: c.ID, Seq: 1, State: StateFailed, Basis: "checked the engine config by hand", Reason: "the node was rebuilt"}
	// Only an administrator, never the system or a node.
	for _, ctx := range []context.Context{testCtx(t), audit.WithActor(testCtx(t), audit.Actor{Kind: audit.ActorNode, ID: n}),
		audit.WithActor(testCtx(t), audit.Actor{Kind: audit.ActorAPIToken, ID: "token-1"})} {
		if err := s.Resolve(ctx, n, r); !errors.Is(err, ErrNotAdmin) {
			t.Fatalf("resolve by %+v: %v", audit.ActorFrom(ctx), err)
		}
	}
	admin := audit.WithActor(testCtx(t), audit.Actor{Kind: audit.ActorAdmin, ID: "admin-1"})
	for _, bad := range []Resolution{
		{CommandID: c.ID, Seq: 1, State: StateFailed, Basis: "checked", Reason: ""},
		{CommandID: c.ID, Seq: 1, State: StateFailed, Basis: "", Reason: "why"},
		{CommandID: c.ID, Seq: 1, State: StateNeedsCheck, Basis: "checked", Reason: "why"},
	} {
		if err := s.Resolve(admin, n, bad); !errors.Is(err, ErrInvalid) {
			t.Errorf("%+v: %v", bad, err)
		}
	}
	var seqBefore int64
	if err := pool.QueryRow(testCtx(t), `SELECT command_seq FROM mimas.nodes WHERE id = $1`, n).Scan(&seqBefore); err != nil {
		t.Fatal(err)
	}
	if err := s.Resolve(admin, n, r); err != nil {
		t.Fatal(err)
	}
	got := stored(t, s, n, 1)
	if got.State != StateFailed || got.Resolution == nil || got.Resolution.ByKind != ResolvedByAdmin || got.Resolution.By != "admin-1" ||
		got.Resolution.Reason != r.Reason || got.Resolution.Basis != r.Basis {
		t.Fatalf("resolved by hand: %+v %+v", got, got.Resolution)
	}
	// Nothing is repeated: no new command, nothing sent.
	var seqAfter, total int64
	if err := pool.QueryRow(testCtx(t), `SELECT command_seq, (SELECT count(*) FROM mimas.commands WHERE node_id = $1)
		FROM mimas.nodes WHERE id = $1`, n).Scan(&seqAfter, &total); err != nil {
		t.Fatal(err)
	}
	if seqAfter != seqBefore || total != 1 {
		t.Fatalf("closing by hand queued something: seq %d -> %d, %d commands", seqBefore, seqAfter, total)
	}
	if d, err := s.Deliver(testCtx(t), nil, n, nil); err != nil || len(d.Commands) != 0 || len(d.NeedsCheck) != 0 {
		t.Fatalf("delivery after closing by hand: %+v %v", d, err)
	}
	// The node's reconciliation does not overwrite the administrator's.
	if err := s.Reconcile(testCtx(t), nil, n, Resolution{CommandID: c.ID, Seq: 1, State: StateFailed, Basis: BasisJournal}); !errors.Is(err, ErrConflict) {
		t.Fatalf("node after the administrator: %v", err)
	}
	if auditCount(t, pool, "command.resolve", audit.ActorAdmin) != 1 {
		t.Fatal("closing by hand is not audited as the administrator's")
	}
}

// The floor: every number below it is finished and never sent again; it
// passes over a number expired before delivery.
func TestTheFloorPassesOverExpiredNumbers(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, pool, "a", KindPing)
	d, err := s.Deliver(testCtx(t), nil, n, nil)
	if err != nil || d.Floor != 1 {
		t.Fatalf("empty queue: floor %d %v", d.Floor, err)
	}
	first := ping(t, s, n, 1)
	overdue(t, pool, first)
	if err := s.ExpireDue(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	ping(t, s, n, 2)
	ping(t, s, n, 3)
	d, err = s.Deliver(testCtx(t), nil, n, nil)
	if err != nil || len(d.Commands) != 2 || d.Floor != 2 {
		t.Fatalf("after expiry of 1: %d commands, floor %d, %v", len(d.Commands), d.Floor, err)
	}
	for _, c := range d.Commands {
		if err := s.Ack(testCtx(t), n, Ack{CommandID: c.ID, Seq: c.Seq, State: StateApplied}); err != nil {
			t.Fatal(err)
		}
	}
	d, err = s.Deliver(testCtx(t), nil, n, nil)
	if err != nil || d.Floor != 4 {
		t.Fatalf("all finished: floor %d %v", d.Floor, err)
	}
}

func TestPurgeRemovesExpiredAndResolvedButNotNeedsCheck(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, pool, "a", KindPing)
	expired, resolvedOld, resolvedNew, waiting := ping(t, s, n, 1), ping(t, s, n, 2), ping(t, s, n, 3), ping(t, s, n, 4)
	overdue(t, pool, expired)
	if err := s.ExpireDue(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	if _, _, err := s.Poll(testCtx(t), n); err != nil {
		t.Fatal(err)
	}
	for _, c := range []Command{resolvedOld, resolvedNew, waiting} {
		overdue(t, pool, c)
	}
	if err := s.ExpireDue(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	for _, c := range []Command{resolvedOld, resolvedNew} {
		if err := s.Reconcile(testCtx(t), nil, n, Resolution{CommandID: c.ID, Seq: c.Seq, State: StateApplied, Basis: BasisJournal}); err != nil {
			t.Fatal(err)
		}
	}
	// All finished 40 days ago; command 2 was also resolved then, command 3
	// only now: it is aged from its resolution.
	if _, err := pool.Exec(testCtx(t), `UPDATE mimas.commands SET finished_at = finished_at - interval '40 days',
		resolved_at = CASE WHEN seq = 2 THEN resolved_at - interval '40 days' ELSE resolved_at END WHERE node_id = $1`, n); err != nil {
		t.Fatal(err)
	}
	deleted, err := s.Purge(testCtx(t), Retention{Age: 30 * 24 * time.Hour, KeepLast: 0, Batch: 10})
	if err != nil || deleted != 2 {
		t.Fatalf("purge: %d %v", deleted, err)
	}
	if got := seqs(t, s, n); len(got) != 2 || got[0] != 3 || got[1] != 4 {
		t.Fatalf("left: %v", got)
	}
}

// An acknowledgement holds the row (applied, not committed) when the
// expiry runs; the expiry waits and leaves the result as it is.
func TestAnExpiryWaitingForAnAcknowledgementKeepsIt(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, pool, "a", KindPing)
	c, err := s.Enqueue(testCtx(t), n, KindPing, json.RawMessage(`{"n":1}`), 1500*time.Millisecond)
	if err != nil {
		t.Fatal(err)
	}
	if _, _, err := s.Poll(testCtx(t), n); err != nil {
		t.Fatal(err)
	}
	ack, err := pool.Begin(testCtx(t))
	if err != nil {
		t.Fatal(err)
	}
	defer ack.Rollback(context.Background())
	// The same change as Store.Ack, made before the deadline and held.
	if _, err := ack.Exec(testCtx(t), `UPDATE mimas.commands SET state = 'applied', finished_at = now() WHERE id = $1`, c.ID); err != nil {
		t.Fatal(err)
	}
	time.Sleep(time.Until(c.Deadline) + 200*time.Millisecond)
	expired := make(chan error, 1)
	go func() { expired <- s.ExpireDue(context.Background()) }()
	waitForLock(t, pool)
	if err := ack.Commit(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	if err := <-expired; err != nil {
		t.Fatal(err)
	}
	if got := stored(t, s, n, 1); got.State != StateApplied {
		t.Fatalf("an acknowledged command became %s", got.State)
	}
}

// Codex review (2026-12-01): a delivery starts before the deadline, then
// waits for the command row while the deadline passes. After the wait the
// command must not be sent: one never delivered becomes expired, one
// delivered before becomes needs_check. Checking the deadline once before
// the wait (with any clock) is not enough.
func deliverAfterAWaitPastTheDeadline(t *testing.T, deliveredBefore bool) (Delivery, Command) {
	t.Helper()
	s, pool := fixture(t)
	n := node(t, s, pool, "a", KindPing)
	c, err := s.Enqueue(testCtx(t), n, KindPing, json.RawMessage(`{"n":1}`), 1500*time.Millisecond)
	if err != nil {
		t.Fatal(err)
	}
	if deliveredBefore {
		if d, err := s.Deliver(testCtx(t), nil, n, nil); err != nil || len(d.Commands) != 1 {
			t.Fatalf("first delivery: %+v %v", d.Commands, err)
		}
	}
	hold, err := pool.Begin(testCtx(t))
	if err != nil {
		t.Fatal(err)
	}
	defer hold.Rollback(context.Background())
	if _, err := hold.Exec(testCtx(t), `SELECT 1 FROM mimas.commands WHERE id = $1 FOR UPDATE`, c.ID); err != nil {
		t.Fatal(err)
	}
	delivered := make(chan Delivery, 1)
	go func() {
		d, err := s.Deliver(context.Background(), nil, n, nil)
		if err != nil {
			t.Error(err)
		}
		delivered <- d
	}()
	waitForLock(t, pool)
	time.Sleep(time.Until(c.Deadline) + 200*time.Millisecond)
	if err := hold.Commit(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	return <-delivered, stored(t, s, n, 1)
}

func TestADeliveryWaitingPastTheDeadlineDoesNotSendANewCommand(t *testing.T) {
	d, got := deliverAfterAWaitPastTheDeadline(t, false)
	if len(d.Commands) != 0 {
		t.Fatalf("sent after the deadline: %+v", d.Commands)
	}
	if got.State != StateExpired || got.DeliveredAt != nil || got.DeliveryCount != 0 {
		t.Fatalf("never delivered, deadline passed during the wait: %+v", got)
	}
}

func TestADeliveryWaitingPastTheDeadlineSendsNothingAgainAndNeedsACheck(t *testing.T) {
	d, got := deliverAfterAWaitPastTheDeadline(t, true)
	if len(d.Commands) != 0 {
		t.Fatalf("sent again after the deadline: %+v", d.Commands)
	}
	if got.State != StateNeedsCheck || got.DeliveredAt == nil || got.DeliveryCount != 1 {
		t.Fatalf("delivered before, deadline passed during the wait: %+v", got)
	}
	if len(d.NeedsCheck) != 1 {
		t.Fatalf("not listed for a check: %+v", d.NeedsCheck)
	}
}
