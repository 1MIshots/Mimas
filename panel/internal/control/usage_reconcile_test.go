package control

import (
	"strconv"
	"testing"

	"github.com/1mishots/mimas/panel/internal/testagent"
	"github.com/1mishots/mimas/panel/internal/usage"
)

// restoreUsage puts a node's usage back to the copy made after its first
// batch: its batches after seq 1 are gone, its chain holds the first
// reading (up, down) and the right's ledger holds ledger.
func (e *env) restoreUsage(node, right string, up, down int64, ledger usage.Usage) {
	e.t.Helper()
	e.asOwner(`DELETE FROM mimas.usage_batches WHERE seq > 1 AND node_id = '` + node + `'`)
	e.asOwner(`UPDATE mimas.usage_progress SET acked_seq = 1 WHERE node_id = '` + node + `'`)
	e.asOwner(`UPDATE mimas.usage_chains SET cum_up = ` + itoa(up) + `, cum_down = ` + itoa(down) + ` WHERE node_id = '` + node + `'`)
	e.asOwner(`UPDATE mimas.quota_ledger SET up = ` + itoa(ledger.Up) + `, down = ` + itoa(ledger.Down) +
		`, uncertain = false WHERE entitlement_id = '` + right + `'`)
}

func itoa(n int64) string { return strconv.FormatInt(n, 10) }

// usageAfterCopy runs three readings of alice's traffic on eu-1: the
// first is in the copy, the second was acknowledged by the old panel after
// the copy (the node dropped it), the third is still pending on the node.
// eu-2 also serves alice and delivered one reading (7, 7) before the copy.
// Then the panel is restored to the copy and enters recovery mode.
func usageAfterCopy(t *testing.T) (*env, *testagent.Agent, string) {
	e, a, _, alice := usageAfterCopyTwo(t)
	return e, a, alice
}

func usageAfterCopyTwo(t *testing.T) (*env, *testagent.Agent, *testagent.Agent, string) {
	t.Helper()
	e := newEnv(t)
	alice := e.grant("alice", "active", 1)
	a, other := e.agent("eu-1"), e.agent("eu-2")
	for _, agent := range []*testagent.Agent{a, other} {
		if err := agent.StartEngine("run-1", []string{alice}); err != nil {
			t.Fatal(err)
		}
	}
	other.Engine.Traffic(alice, 7, 7)
	if err := other.Collect(); err != nil {
		t.Fatal(err)
	}
	drain(t, other)
	for _, bytes := range [][2]int64{{100, 200}, {10, 20}} {
		a.Engine.Traffic(alice, bytes[0], bytes[1])
		if err := a.Collect(); err != nil {
			t.Fatal(err)
		}
		drain(t, a)
	}
	a.Engine.Traffic(alice, 1, 2)
	if err := a.Collect(); err != nil {
		t.Fatal(err)
	}
	e.restoreUsage(a.NodeID, alice, 100, 200, usage.Usage{Up: 107, Down: 207})
	e.asOwner(enterRecovery)
	return e, a, other, alice
}

// After a restore the node no longer has the batches the old panel
// acknowledged after the copy (ADR-0024 п. 5, A2 step 9д-2б). Without
// reconciliation the restored panel waits for them forever and stores
// nothing after them. With it, the node's hello says what it has dropped;
// the panel skips those batches, marks the node's rights uncertain (their
// bytes are unknown, never free) and takes each chain's next reading as
// its new base once. The node's later usage is counted.
func TestUsageAfterTheCopyIsCountedAndTheGapUncertain(t *testing.T) {
	e, a, alice := usageAfterCopy(t)
	if err := a.Hello(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	if u := e.usageOf(alice); u != (usage.Usage{Up: 107, Down: 207, Uncertain: true}) {
		t.Fatalf("after the hello: %+v", u)
	}
	var from, to int64
	if err := e.pool.QueryRow(testCtx(t), `SELECT (details->>'from_seq')::bigint, (details->>'to_seq')::bigint
		FROM mimas.audit_events WHERE action = 'usage.skipped_after_restore' AND target_id = $1`, a.NodeID).Scan(&from, &to); err != nil || from != 2 || to != 2 {
		t.Fatalf("the skip is not audited: %d-%d %v", from, to, err)
	}
	drain(t, a)
	if u := e.usageOf(alice); u != (usage.Usage{Up: 108, Down: 209, Uncertain: true}) {
		t.Fatalf("after the delivery: %+v", u)
	}
	// From now on the chain is strict again.
	a.Engine.Traffic(alice, 5, 5)
	if err := a.Collect(); err != nil {
		t.Fatal(err)
	}
	if _, err := a.Deliver(testCtx(t), func(b []usage.Batch) []usage.Batch {
		b[0].CumUp++ // the chain continues from the new base, not from here
		return b
	}); err == nil {
		t.Fatal("a broken chain after the new base was accepted")
	}
	drain(t, a)
	if u := e.usageOf(alice); u != (usage.Usage{Up: 113, Down: 214, Uncertain: true}) {
		t.Fatalf("after the next reading: %+v", u)
	}
}

// The new base may not lie below what the copy counted: a counter of one
// engine run never goes down.
func TestTheNewBaseIsNotBelowTheCopy(t *testing.T) {
	e, a, alice := usageAfterCopy(t)
	if err := a.Hello(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	if _, err := a.Deliver(testCtx(t), func(b []usage.Batch) []usage.Batch {
		b[0].CumUp, b[0].CumDown = 50, 60 // base 49, 58: below 100, 200
		return b
	}); err == nil {
		t.Fatal("a base below the copy was accepted")
	}
	drain(t, a)
	if u := e.usageOf(alice); u != (usage.Usage{Up: 108, Down: 209, Uncertain: true}) {
		t.Fatalf("after the delivery: %+v", u)
	}
}

// Only chains that were running when the node said hello take a new base:
// a counter epoch the node starts later begins from zero as always.
func TestALaterCounterEpochStartsFromZero(t *testing.T) {
	_, a, alice := usageAfterCopy(t)
	if err := a.Hello(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	drain(t, a)
	if err := a.StartEngine("run-2", []string{alice}); err != nil {
		t.Fatal(err)
	}
	drain(t, a) // the lost record of run-1
	a.Engine.Traffic(alice, 3, 3)
	if err := a.Collect(); err != nil {
		t.Fatal(err)
	}
	if _, err := a.Deliver(testCtx(t), func(b []usage.Batch) []usage.Batch {
		b[0].CumUp, b[0].CumDown = 30, 30 // a first reading of a new epoch above its bytes
		return b
	}); err == nil {
		t.Fatal("a new counter epoch took a base")
	}
}

// Outside recovery mode nothing is skipped: a gap is waited for as always
// and nothing is marked.
func TestNothingIsSkippedWithoutTheNodesWord(t *testing.T) {
	e, a, alice := usageAfterCopy(t)
	e.asOwner(leaveRecovery)
	_ = a.Hello(testCtx(t))
	if acked, err := a.Deliver(testCtx(t), nil); err != nil || acked != 1 {
		t.Fatalf("outside recovery mode: acked %d, %v", acked, err)
	}
	if u := e.usageOf(alice); u != (usage.Usage{Up: 107, Down: 207}) {
		t.Fatalf("outside recovery mode: %+v", u)
	}
}

// Only the node that said hello skips: another node's usage continues in
// order, from its own acknowledged number.
func TestOnlyThisNodesUsageIsSkipped(t *testing.T) {
	e, a, other, alice := usageAfterCopyTwo(t)
	if err := a.Hello(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	other.Engine.Traffic(alice, 1, 1)
	if err := other.Collect(); err != nil {
		t.Fatal(err)
	}
	if acked, err := other.Deliver(testCtx(t), nil); err != nil || acked != 2 {
		t.Fatalf("the other node: acked %d, %v", acked, err)
	}
	if u := e.usageOf(alice); u != (usage.Usage{Up: 108, Down: 208, Uncertain: true}) {
		t.Fatalf("after the other node: %+v", u)
	}
}

// A node whose dropped batches the copy still holds skips nothing: its
// rights are not marked and its chains stay strict.
func TestNothingIsSkippedWhenTheCopyHoldsIt(t *testing.T) {
	e, _, other, alice := usageAfterCopyTwo(t)
	if err := other.Hello(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	if u := e.usageOf(alice); u != (usage.Usage{Up: 107, Down: 207}) {
		t.Fatalf("after the hello: %+v", u)
	}
	other.Engine.Traffic(alice, 1, 1)
	if err := other.Collect(); err != nil {
		t.Fatal(err)
	}
	if _, err := other.Deliver(testCtx(t), func(b []usage.Batch) []usage.Batch {
		b[0].CumUp++
		return b
	}); err == nil {
		t.Fatal("a broken chain was accepted without a skip")
	}
}
