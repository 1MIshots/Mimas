package control

import (
	"errors"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/audit"
	"github.com/1mishots/mimas/panel/internal/commands"
	"github.com/1mishots/mimas/panel/internal/testagent"
)

// ADR-0021 Н1, Н2 end to end with the test agent over the real control
// endpoint (model in memory: the agent's journal is not written to disk
// here; durable writes and power loss are R12).

func (e *env) overdue(c commands.Command) {
	e.t.Helper()
	if _, err := e.pool.Exec(testCtx(e.t), `UPDATE mimas.commands SET deadline = now() - interval '1 second',
		created_at = least(created_at, now() - interval '2 seconds') WHERE id = $1`, c.ID); err != nil {
		e.t.Fatal(err)
	}
	if err := e.cmds.ExpireDue(testCtx(e.t)); err != nil {
		e.t.Fatal(err)
	}
}

func (e *env) state(nodeID string, seq int64) commands.Command {
	e.t.Helper()
	list, err := e.cmds.List(testCtx(e.t), nodeID, seq-1, 1)
	if err != nil || len(list) != 1 {
		e.t.Fatalf("command %d: %v %+v", seq, err, list)
	}
	return list[0]
}

// The owner's scenario (2026-12-01): command 1 expires on the panel and
// never reaches the node; 2 and 3 run; the history is cleaned on both
// sides; the agent restarts; the old messages are replayed. None runs
// again, new commands go on, and the journal stays bounded over many
// rounds with more expired numbers.
func TestAnExpiredNumberDoesNotStopTheNodeAndOldMessagesDoNotRun(t *testing.T) {
	e := newEnv(t)
	a := e.agent("eu-1")
	c1 := e.queue(a.NodeID, 1)
	e.overdue(c1)
	if got := e.state(a.NodeID, 1); got.State != commands.StateExpired {
		t.Fatalf("command 1: %s", got.State)
	}
	c2, c3 := e.queue(a.NodeID, 2), e.queue(a.NodeID, 3)
	if refused, err := a.PollCommands(testCtx(t)); err != nil || len(refused) != 0 || a.CommandRuns() != 2 {
		t.Fatalf("poll: %v %v, runs %d", refused, err, a.CommandRuns())
	}
	for _, seq := range []int64{2, 3} {
		if got := e.state(a.NodeID, seq); got.State != commands.StateApplied {
			t.Fatalf("command %d: %s", seq, got.State)
		}
	}
	// The mark passed the expired number 1 instead of stopping before it.
	if hwm, _ := a.CommandJournal(); hwm != 3 {
		t.Fatalf("mark: %d, want 3", hwm)
	}
	if n := a.PurgeCommandJournal(); n != 2 {
		t.Fatalf("agent journal cleaned: %d", n)
	}
	if _, err := e.pool.Exec(testCtx(t), `UPDATE mimas.commands SET finished_at = finished_at - interval '40 days' WHERE node_id = $1`, a.NodeID); err != nil {
		t.Fatal(err)
	}
	if n, err := e.cmds.Purge(testCtx(t), commands.Retention{Age: 30 * 24 * time.Hour, KeepLast: 0, Batch: 10}); err != nil || n != 3 {
		t.Fatalf("panel purge: %d %v", n, err)
	}
	a.Restart()
	// The old messages as they were (command 1 with its original deadline,
	// as if a copy had been kept somewhere on the way).
	for _, old := range []commands.Command{c1, c2, c3} {
		msg := testagent.CommandMsg{ID: old.ID, Seq: old.Seq, Epoch: a.Epoch(), Deadline: old.Deadline}
		if _, _, err := a.ApplyCommand(msg); !errors.Is(err, testagent.ErrReplay) {
			t.Fatalf("replay of %d: %v", old.Seq, err)
		}
	}
	if a.CommandRuns() != 2 {
		t.Fatalf("runs after replays: %d", a.CommandRuns())
	}
	// Many rounds, every third command expiring before delivery: the new
	// ones run, the mark follows the numbers, the journal does not grow.
	runs := 2
	for i := 4; i <= 60; i++ {
		c := e.queue(a.NodeID, i%7+1)
		if i%3 == 0 {
			e.overdue(c)
		} else {
			runs++
		}
		if _, err := a.PollCommands(testCtx(t)); err != nil {
			t.Fatal(err)
		}
		a.PurgeCommandJournal()
		if hwm, entries := a.CommandJournal(); hwm != int64(i) || entries != 0 {
			t.Fatalf("round %d: mark %d, %d journal entries", i, hwm, entries)
		}
	}
	if a.CommandRuns() != runs {
		t.Fatalf("runs: %d, want %d", a.CommandRuns(), runs)
	}
}

// A result the panel did not get by the deadline is reconciled from the
// node's journal, without running the command again. A command whose
// outcome the node does not know stays needs_check until an administrator
// closes it; that closing runs nothing either.
func TestALateResultIsReconciledAndAnUnknownOneWaits(t *testing.T) {
	e := newEnv(t)
	a := e.agent("eu-1")
	c := e.queue(a.NodeID, 1)
	// The panel delivers; the node runs the command; the result is lost.
	sent, _, err := e.cmds.Poll(testCtx(t), a.NodeID)
	if err != nil || len(sent) != 1 {
		t.Fatalf("delivery: %v %v", sent, err)
	}
	if _, _, err := a.ApplyCommand(testagent.CommandMsg{ID: c.ID, Seq: 1, Epoch: a.Epoch(), Deadline: c.Deadline}); err != nil {
		t.Fatal(err)
	}
	e.overdue(c)
	if got := e.state(a.NodeID, 1); got.State != commands.StateNeedsCheck {
		t.Fatalf("after the deadline: %s", got.State)
	}
	if _, err := a.PollCommands(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	got := e.state(a.NodeID, 1)
	if got.State != commands.StateApplied || got.Resolution == nil || got.Resolution.ByKind != commands.ResolvedByNode ||
		got.Resolution.Basis != commands.BasisJournal || a.CommandRuns() != 1 {
		t.Fatalf("reconciled: %+v %+v, runs %d", got, got.Resolution, a.CommandRuns())
	}

	// The node crashes while running command 2: it reports needs_check and
	// cannot tell more.
	a.CrashNextCommand()
	u := e.queue(a.NodeID, 2)
	for range 3 {
		if _, err := a.PollCommands(testCtx(t)); err != nil {
			t.Fatal(err)
		}
	}
	if got := e.state(a.NodeID, 2); got.State != commands.StateNeedsCheck || got.Resolution != nil {
		t.Fatalf("unknown outcome: %+v", got)
	}
	// The panel recorded needs_check, so the node may forget the entry: the
	// mark alone keeps the command from running again.
	if a.PurgeCommandJournal(); a.CommandRuns() != 2 {
		t.Fatalf("runs: %d", a.CommandRuns())
	}
	if hwm, entries := a.CommandJournal(); hwm != 2 || entries != 0 {
		t.Fatalf("journal with an unknown outcome recorded: mark %d, %d entries", hwm, entries)
	}
	admin := audit.WithActor(testCtx(t), audit.Actor{Kind: audit.ActorAdmin, ID: "admin-1"})
	if err := e.cmds.Resolve(admin, a.NodeID, commands.Resolution{CommandID: u.ID, Seq: 2, State: commands.StateFailed,
		Basis: "engine config checked by hand", Reason: "the node lost the result"}); err != nil {
		t.Fatal(err)
	}
	if _, err := a.PollCommands(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	a.PurgeCommandJournal()
	if _, entries := a.CommandJournal(); entries != 0 {
		t.Fatalf("journal after closing by hand: %d entries", entries)
	}
	a.Restart()
	if _, _, err := a.ApplyCommand(testagent.CommandMsg{ID: u.ID, Seq: 2, Epoch: a.Epoch(), Deadline: u.Deadline}); !errors.Is(err, testagent.ErrReplay) {
		t.Fatalf("replay of the closed command: %v", err)
	}
	if got := e.state(a.NodeID, 2); got.State != commands.StateFailed || got.Resolution.ByKind != commands.ResolvedByAdmin || a.CommandRuns() != 2 {
		t.Fatalf("closed by hand: %+v, runs %d", got, a.CommandRuns())
	}
}

// The stream carries the same contract as polling: a floor line when the
// floor or the list of commands waiting for a check changes, and a
// reconciliation answered by a reconcile_result.
func TestTheStreamSendsTheFloorAndTakesReconciliations(t *testing.T) {
	e := newEnvTiming(t, fastTiming)
	id, cert := e.streamingNode("eu-1")
	c := e.queue(id, 1)
	s := e.openStream(&cert)
	if got := s.next("command", 3*time.Second); got["command_id"] != c.ID {
		t.Fatalf("command: %v", got)
	}
	if f := s.next("floor", 3*time.Second); f["floor"].(float64) != 1 || len(f["needs_check"].([]any)) != 0 {
		t.Fatalf("first floor: %v", f)
	}
	e.overdue(c)
	f := s.next("floor", 3*time.Second)
	waiting := f["needs_check"].([]any)
	if f["floor"].(float64) != 2 || len(waiting) != 1 || waiting[0].(map[string]any)["command_id"] != c.ID {
		t.Fatalf("floor after expiry: %v", f)
	}
	s.send(map[string]any{"type": "reconcile", "command_id": c.ID, "seq": 1, "state": "applied", "basis": "guess"})
	if r := s.next("reconcile_result", 3*time.Second); r["status"] != "invalid" {
		t.Fatalf("reconciliation without a journal basis: %v", r)
	}
	s.send(map[string]any{"type": "reconcile", "command_id": c.ID, "seq": 1, "state": "applied", "basis": "journal"})
	if r := s.next("reconcile_result", 3*time.Second); r["command_id"] != c.ID || r["status"] != "recorded" {
		t.Fatalf("reconciliation: %v", r)
	}
	if f := s.next("floor", 3*time.Second); len(f["needs_check"].([]any)) != 0 {
		t.Fatalf("floor after the reconciliation: %v", f)
	}
	if got := e.state(id, 1); got.State != commands.StateApplied || got.Resolution == nil || got.Resolution.ByKind != commands.ResolvedByNode {
		t.Fatalf("reconciled on the stream: %+v", got)
	}
	// An acknowledgement carrying a basis is not a valid message.
	s.send(map[string]any{"type": "ack", "command_id": c.ID, "seq": 1, "state": "applied", "basis": "journal"})
	if reason := s.ended(3 * time.Second); reason != "bad_message" {
		t.Fatalf("ack with a basis: %s", reason)
	}
}
