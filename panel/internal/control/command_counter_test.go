package control

import (
	"testing"
)

// After a restore the next command reaches the node and runs (ADR-0024
// п. 5, A2 step 9д-2а). The copy was made when the panel had numbered one
// command; the node ran three. Without raising the counter the restored
// panel would number its next command 2, and the node would take it as a
// replay of a command it ran and never run it.
func TestARestoredPanelNumbersCommandsAboveTheNode(t *testing.T) {
	e := newEnvTiming(t, fastTiming)
	a := e.agent("eu-1")
	for n := 1; n <= 3; n++ {
		e.queue(a.NodeID, n)
	}
	if _, err := a.PollCommands(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	if runs := a.CommandRuns(); runs != 3 {
		t.Fatalf("runs before the restore: %d", runs)
	}
	// The copy: one command, the counter at 1.
	e.asOwner(`DELETE FROM mimas.commands WHERE seq > 1`)
	e.asOwner(`UPDATE mimas.nodes SET command_seq = 1`)
	e.asOwner(enterRecovery)
	if err := a.Hello(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	// The end of recovery mode (step 9и) is not there yet: the test leaves
	// it as the owner.
	e.asOwner(leaveRecovery)
	next := e.queue(a.NodeID, 4)
	if next.Seq != 4 {
		t.Fatalf("the next command is numbered %d", next.Seq)
	}
	if _, err := a.PollCommands(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	if runs := a.CommandRuns(); runs != 4 {
		t.Fatalf("the command after the restore did not run: %d runs", runs)
	}
}
