package control

import (
	"errors"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/commands"
	"github.com/1mishots/mimas/panel/internal/testagent"
)

// ADR-0021 (R19) end to end: commands run once on the test agent, the panel
// purges its history, the agent cleans its journal and restarts; an old
// command replayed then is refused and not run, numbers go on, and a new
// command runs.
func TestAReplayedCommandAfterCleanupAndRestartDoesNotRun(t *testing.T) {
	e := newEnv(t)
	a := e.agent("eu-1")
	first, second := e.queue(a.NodeID, 1), e.queue(a.NodeID, 2)
	if refused, err := a.PollCommands(testCtx(t)); err != nil || len(refused) != 0 || a.CommandRuns() != 2 {
		t.Fatalf("first poll: %v %v, runs %d", refused, err, a.CommandRuns())
	}
	stored, _ := e.cmds.List(testCtx(t), a.NodeID, 0, 100)
	if len(stored) != 2 || stored[0].State != commands.StateApplied || stored[1].State != commands.StateApplied {
		t.Fatalf("after acknowledgements: %+v", stored)
	}
	if _, err := e.pool.Exec(testCtx(t), `UPDATE mimas.commands SET finished_at = finished_at - interval '40 days' WHERE node_id = $1`, a.NodeID); err != nil {
		t.Fatal(err)
	}
	if n, err := e.cmds.Purge(testCtx(t), commands.Retention{Age: 30 * 24 * time.Hour, KeepLast: 0, Batch: 10}); err != nil || n != 2 {
		t.Fatalf("panel purge: %d %v", n, err)
	}
	if n := a.PurgeCommandJournal(); n != 2 {
		t.Fatalf("agent journal purge: %d", n)
	}
	a.Restart()
	for _, old := range []commands.Command{first, second} {
		msg := testagent.CommandMsg{ID: old.ID, Seq: old.Seq, Epoch: a.Epoch(), Deadline: old.Deadline}
		if _, _, err := a.ApplyCommand(msg); !errors.Is(err, testagent.ErrReplay) {
			t.Fatalf("replay of seq %d: %v", old.Seq, err)
		}
	}
	third := e.queue(a.NodeID, 3)
	if third.Seq != 3 {
		t.Fatalf("after the purge the next number is %d", third.Seq)
	}
	if refused, err := a.PollCommands(testCtx(t)); err != nil || len(refused) != 0 || a.CommandRuns() != 3 {
		t.Fatalf("new command: %v %v, runs %d", refused, err, a.CommandRuns())
	}
}
