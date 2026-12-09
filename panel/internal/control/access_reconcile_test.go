package control

import (
	"errors"
	"slices"
	"strings"
	"testing"

	"github.com/1mishots/mimas/panel/internal/testagent"
)

// copyAccess keeps the Access State tables as a backup would, and
// restoreAccess puts them back: the panel returns to the copy's versions.
func (e *env) copyAccess() {
	e.t.Helper()
	for _, table := range []string{"access_states", "access_entries", "access_deltas"} {
		e.asOwner(`CREATE TABLE public.copy_` + table + ` AS SELECT * FROM mimas.` + table)
	}
}

func (e *env) restoreAccess() {
	e.t.Helper()
	e.asOwner(`DELETE FROM mimas.access_deltas`)
	e.asOwner(`INSERT INTO mimas.access_deltas SELECT * FROM public.copy_access_deltas`)
	e.asOwner(`UPDATE mimas.access_entries a SET entry = c.entry, changed_seq = c.changed_seq FROM public.copy_access_entries c
		WHERE c.engine_instance_id = a.engine_instance_id AND c.entitlement_id = a.entitlement_id`)
	e.asOwner(`UPDATE mimas.access_states s SET seq = c.seq, hash = c.hash, base_seq = c.base_seq, base_hash = c.base_hash,
		applied_seq = c.applied_seq, applied_hash = c.applied_hash, applied_at = c.applied_at
		FROM public.copy_access_states c WHERE c.engine_instance_id = s.engine_instance_id`)
}

func (e *env) accessSeq(nodeID string) (seq, base int64, deltas int) {
	e.t.Helper()
	if err := e.pool.QueryRow(testCtx(e.t), `SELECT s.seq, s.base_seq,
		(SELECT count(*) FROM mimas.access_deltas d WHERE d.engine_instance_id = s.engine_instance_id)
		FROM mimas.access_states s JOIN mimas.engine_instances i ON i.id = s.engine_instance_id WHERE i.node_id = $1`,
		nodeID).Scan(&seq, &base, &deltas); err != nil {
		e.t.Fatal(err)
	}
	return seq, base, deltas
}

// After a restore the node holds a newer Access State than the copy
// (ADR-0024 п. 5, A2 step 9д-2в): bob's right changed after the copy. In
// recovery mode the node's hello makes the panel number its own set above
// the node's version, with no deltas before it: after the mode the node
// gets the panel's set as a snapshot, never deltas from a version it does
// not share, and confirms it by its hash. Without this the node is ahead
// of the panel and gets nothing (reconcile_required).
func TestTheAccessStateIsNumberedAboveTheNode(t *testing.T) {
	e := newEnvTiming(t, fastTiming)
	alice := e.grant("alice", "active", 1)
	a := e.agent("eu-1")
	bob := e.grant("bob", "active", 1) // a delta the copy keeps
	if err := a.Sync(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	e.copyAccess()
	e.grant("bob", "active", 2)
	if err := a.Sync(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	nodeSeq, _, _ := a.State()
	e.restoreAccess()
	if seq, _, deltas := e.accessSeq(a.NodeID); seq >= nodeSeq || deltas == 0 {
		t.Fatalf("the copy is not behind the node with deltas: panel %d with %d deltas, node %d", seq, deltas, nodeSeq)
	}
	e.asOwner(enterRecovery)
	if err := a.Hello(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	if seq, base, deltas := e.accessSeq(a.NodeID); seq != nodeSeq+1 || base != seq || deltas != 0 {
		t.Fatalf("panel at %d, base %d, %d deltas; node at %d", seq, base, deltas, nodeSeq)
	}
	var from, to int64
	if err := e.pool.QueryRow(testCtx(t), `SELECT (details->>'from_seq')::bigint, (details->>'to_seq')::bigint
		FROM mimas.audit_events WHERE action = 'access.renumbered_after_restore' AND target_id = $1`, a.NodeID).Scan(&from, &to); err != nil ||
		from+1 != nodeSeq || to != nodeSeq+1 {
		t.Fatalf("the renumbering is not audited: %d-%d %v", from, to, err)
	}
	// A second hello changes nothing more.
	if err := a.Hello(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	var events int
	if err := e.pool.QueryRow(testCtx(t), `SELECT count(*) FROM mimas.audit_events WHERE action = 'access.renumbered_after_restore'`).
		Scan(&events); err != nil || events != 1 {
		t.Fatalf("after a second hello: %d renumberings %v", events, err)
	}
	if seq, _, _ := e.accessSeq(a.NodeID); seq != nodeSeq+1 {
		t.Fatalf("after a second hello: %d", seq)
	}
	e.asOwner(leaveRecovery)
	earlier := len(a.Modes())
	if err := a.Sync(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	if modes := a.Modes()[earlier:]; !slices.Equal(modes, []string{"snapshot", "current"}) {
		t.Fatalf("modes after the mode %v", modes)
	}
	e.inSync(a, alice, bob)
}

// Without the renumbering the restored panel refuses the node: the guard
// the reconciliation replaces.
func TestANodeAheadOfTheCopyIsRefusedOutsideRecovery(t *testing.T) {
	e := newEnvTiming(t, fastTiming)
	e.grant("bob", "active", 1)
	a := e.agent("eu-1")
	if err := a.Sync(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	e.copyAccess()
	e.grant("bob", "active", 2)
	if err := a.Sync(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	e.restoreAccess()
	if err := a.Hello(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	if err := a.Sync(testCtx(t)); !errors.Is(err, testagent.ErrReconcile) {
		t.Fatalf("sync: %v", err)
	}
}

// A node at the copy's version with the same set keeps it: nothing is
// renumbered, its deltas stay. A node at the copy's version with another
// set is renumbered as one ahead of it.
func TestTheSameVersionIsKeptAndAnotherSetRenumbered(t *testing.T) {
	e := newEnvTiming(t, fastTiming)
	e.grant("alice", "active", 1)
	e.grant("bob", "active", 1)
	same := e.agent("eu-1")
	if err := same.Sync(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	otherID, cert := e.streamingNode("eu-2")
	other, _, _ := e.accessSeq(otherID)
	e.asOwner(enterRecovery)
	before, base, deltas := e.accessSeq(same.NodeID)
	if err := same.Hello(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	if seq, b, d := e.accessSeq(same.NodeID); seq != before || b != base || d != deltas {
		t.Fatalf("the same set was renumbered: %d %d %d, was %d %d %d", seq, b, d, before, base, deltas)
	}
	evidence := map[string]any{"command_seq": 0, "usage_counter_epoch": 0, "usage_seq": 0, "usage_acked_seq": 0,
		"access_states": []map[string]any{{"instance": testagent.Instance, "version": other, "hash": strings.Repeat("f", 64)}}}
	if status, out := e.post(e.client(&cert, 0), "/v1/hello", map[string]any{"control_epoch": 1, "protocol_versions": []int{1},
		"agent_version": "0.1.0", "command_kinds": []string{"ping"}, "evidence": evidence}); status != 200 {
		t.Fatalf("hello: %d %v", status, out)
	}
	if seq, _, _ := e.accessSeq(otherID); seq != other+1 {
		t.Fatalf("another set at the same version: panel at %d, node at %d", seq, other)
	}
	if seq, _, _ := e.accessSeq(same.NodeID); seq != before {
		t.Fatalf("the other node's hello renumbered this one: %d", seq)
	}
}
