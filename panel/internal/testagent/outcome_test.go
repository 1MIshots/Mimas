package testagent

import (
	"errors"
	"testing"
	"time"
)

// ADR-0021 Н1, Н2 on the node: the panel's floor raises the high-water mark
// over a number expired before delivery; only results the journal knows
// are reconciled.

func TestTheFloorPassesANumberThatNeverArrived(t *testing.T) {
	a, now := commandAgent(t)
	cmd := func(id string, seq int64) CommandMsg {
		return CommandMsg{ID: id, Seq: seq, Epoch: 1, Deadline: now.Add(time.Hour)}
	}
	// Command 1 expired on the panel and never reached the node; 2 and 3 ran.
	for _, c := range []CommandMsg{cmd("c2", 2), cmd("c3", 3)} {
		if _, _, err := a.ApplyCommand(c); err != nil {
			t.Fatal(err)
		}
	}
	if hwm, entries := a.CommandJournal(); hwm != 0 || entries != 2 {
		t.Fatalf("before the floor: mark %d, %d entries", hwm, entries)
	}
	// A floor of another epoch is refused and changes nothing.
	if err := a.AdvanceFloor(0, 4, nil); !errors.Is(err, ErrEpochRefused) {
		t.Fatalf("floor of another epoch: %v", err)
	}
	if hwm, _ := a.CommandJournal(); hwm != 0 {
		t.Fatalf("mark after a refused floor: %d", hwm)
	}
	if err := a.AdvanceFloor(1, 4, nil); err != nil {
		t.Fatal(err)
	}
	// The panel holds final outcomes below the floor: the journal is cleaned.
	if n := a.PurgeCommandJournal(); n != 2 {
		t.Fatalf("entries removed: %d", n)
	}
	if hwm, entries := a.CommandJournal(); hwm != 3 || entries != 0 {
		t.Fatalf("after the floor: mark %d, %d entries", hwm, entries)
	}
	a.Restart()
	for _, old := range []CommandMsg{cmd("c1", 1), cmd("c2", 2), cmd("c3", 3)} {
		if _, _, err := a.ApplyCommand(old); !errors.Is(err, ErrReplay) {
			t.Fatalf("old %s after the floor: %v", old.ID, err)
		}
	}
	// A lower floor (an old message) never lowers the mark.
	if err := a.AdvanceFloor(1, 2, nil); err != nil {
		t.Fatal(err)
	}
	if hwm, _ := a.CommandJournal(); hwm != 3 {
		t.Fatalf("mark after an old floor: %d", hwm)
	}
	if state, _, err := a.ApplyCommand(cmd("c4", 4)); err != nil || state != "applied" || a.CommandRuns() != 3 {
		t.Fatalf("new command: %s %v, runs %d", state, err, a.CommandRuns())
	}
}

func TestOnlyKnownOutcomesAreReconciled(t *testing.T) {
	a, now := commandAgent(t)
	a.CrashNextCommand()
	crashed := CommandMsg{ID: "c1", Seq: 1, Epoch: 1, Deadline: now.Add(time.Hour)}
	if state, _, err := a.ApplyCommand(crashed); err != nil || state != "needs_check" {
		t.Fatalf("crashed command: %s %v", state, err)
	}
	if _, _, err := a.ApplyCommand(CommandMsg{ID: "c2", Seq: 2, Epoch: 1, Deadline: now.Add(time.Hour)}); err != nil {
		t.Fatal(err)
	}
	// The crashed command is never run again.
	if _, replay, err := a.ApplyCommand(crashed); err != nil || !replay || a.CommandRuns() != 2 {
		t.Fatalf("crashed command again: %v %v, runs %d", replay, err, a.CommandRuns())
	}
	waiting := []CommandRef{{ID: "c1", Seq: 1}, {ID: "c2", Seq: 2}, {ID: "c9", Seq: 9}, {ID: "other", Seq: 2}}
	got := a.Reconcilable(waiting)
	if len(got) != 1 || got[0]["command_id"] != "c2" || got[0]["state"] != "applied" || got[0]["basis"] != "journal" {
		t.Fatalf("reconcilable: %v", got)
	}
	// Results still waiting for a check are kept.
	if err := a.AdvanceFloor(1, 3, waiting[:2]); err != nil {
		t.Fatal(err)
	}
	if n := a.PurgeCommandJournal(); n != 0 {
		t.Fatalf("removed results waiting for a check: %d", n)
	}
	// c2 was reconciled, c1 closed by an administrator: neither is listed.
	if err := a.AdvanceFloor(1, 3, nil); err != nil {
		t.Fatal(err)
	}
	if n := a.PurgeCommandJournal(); n != 2 {
		t.Fatalf("removed after both closed: %d", n)
	}
	if _, _, err := a.ApplyCommand(crashed); !errors.Is(err, ErrReplay) {
		t.Fatalf("crashed command after cleanup: %v", err)
	}
}
