package testagent

import (
	"errors"
	"testing"
	"time"
)

// ADR-0021 У3: a command runs at most once, also after the journal of
// command ids was cleaned and the node restarted.

func commandAgent(t *testing.T) (*Agent, time.Time) {
	t.Helper()
	a := newJournalAgent()
	a.epoch = 1
	now := time.Now()
	a.SetClock(func() time.Time { return now })
	return a, now
}

func TestAReplayAfterJournalCleanupAndRestartDoesNotRun(t *testing.T) {
	a, now := commandAgent(t)
	first := CommandMsg{ID: "c1", Seq: 1, Epoch: 1, Deadline: now.Add(time.Hour)}
	if state, replay, err := a.ApplyCommand(first); err != nil || state != "applied" || replay {
		t.Fatalf("first run: %s %v %v", state, replay, err)
	}
	// The acknowledgement was lost: the same command again is answered, not run.
	if state, replay, err := a.ApplyCommand(first); err != nil || state != "applied" || !replay || a.CommandRuns() != 1 {
		t.Fatalf("redelivery before the result was recorded: %s %v %v, runs %d", state, replay, err, a.CommandRuns())
	}
	a.ConfirmCommand("c1")
	if n := a.PurgeCommandJournal(); n != 1 {
		t.Fatalf("journal entries removed: %d", n)
	}
	a.Restart()
	// The journal no longer knows c1; the high-water mark refuses it.
	if _, _, err := a.ApplyCommand(first); !errors.Is(err, ErrReplay) {
		t.Fatalf("replay after cleanup and restart: %v", err)
	}
	// A command of another epoch is refused before anything else.
	if _, _, err := a.ApplyCommand(CommandMsg{ID: "c9", Seq: 9, Epoch: 0, Deadline: now.Add(time.Hour)}); !errors.Is(err, ErrEpochRefused) {
		t.Fatalf("old epoch: %v", err)
	}
	// An expired command is answered failed and never run.
	if state, _, err := a.ApplyCommand(CommandMsg{ID: "c2", Seq: 2, Epoch: 1, Deadline: now}); err != nil || state != "failed" {
		t.Fatalf("expired: %s %v", state, err)
	}
	// A new command runs.
	if state, _, err := a.ApplyCommand(CommandMsg{ID: "c3", Seq: 3, Epoch: 1, Deadline: now.Add(time.Hour)}); err != nil || state != "applied" {
		t.Fatalf("new command: %s %v", state, err)
	}
	if a.CommandRuns() != 2 {
		t.Fatalf("runs: %d, want 2 (c1 once, c3 once)", a.CommandRuns())
	}
}

func TestTheHighWaterMarkMovesOnlyOverFinishedCommands(t *testing.T) {
	a, now := commandAgent(t)
	cmd := func(id string, seq int64) CommandMsg {
		return CommandMsg{ID: id, Seq: seq, Epoch: 1, Deadline: now.Add(time.Hour)}
	}
	if _, _, err := a.ApplyCommand(cmd("c2", 2)); err != nil {
		t.Fatal(err)
	}
	if a.commands.hwm != 0 {
		t.Fatalf("mark over a gap: %d", a.commands.hwm)
	}
	// Unconfirmed or above the mark: not forgotten.
	a.ConfirmCommand("c2")
	if n := a.PurgeCommandJournal(); n != 0 {
		t.Fatalf("forgot a result above the mark: %d", n)
	}
	if _, _, err := a.ApplyCommand(cmd("c1", 1)); err != nil {
		t.Fatal(err)
	}
	if a.commands.hwm != 2 {
		t.Fatalf("mark after the gap closed: %d", a.commands.hwm)
	}
	// A number reused with another id is a replay, not a new command.
	if _, _, err := a.ApplyCommand(cmd("other", 2)); !errors.Is(err, ErrReplay) {
		t.Fatalf("reused number: %v", err)
	}
	// An unconfirmed result is kept by a purge.
	if n := a.PurgeCommandJournal(); n != 1 {
		t.Fatalf("purge kept the unconfirmed c1? removed %d", n)
	}
	if _, replay, err := a.ApplyCommand(cmd("c1", 1)); err != nil || !replay {
		t.Fatalf("unconfirmed c1 must still be answered: %v %v", replay, err)
	}
}
