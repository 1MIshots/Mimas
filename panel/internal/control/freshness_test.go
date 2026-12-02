package control

import (
	"encoding/json"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/commands"
	"github.com/1mishots/mimas/panel/internal/usage"
)

// ADR-0021 У1: a heartbeat does not make a node's usage fresh; only a usage
// delivery after a successful reading does.
func TestAHeartbeatDoesNotMakeUsageFresh(t *testing.T) {
	e := newEnv(t)
	alice := e.grant("alice", "active", 1)
	id, cert := e.streamingNode("eu-1")
	c := e.client(&cert, 0)
	for range 3 {
		if status, _ := e.post(c, "/v1/heartbeat", map[string]any{"protocol_version": 1, "agent_version": "0.1.0"}); status != 200 {
			t.Fatalf("heartbeat: %d", status)
		}
	}
	if status, _ := e.post(c, "/v1/usage", map[string]any{"batches": []any{}}); status != 200 {
		t.Fatalf("delivery without a reading: %d", status)
	}
	report := func() usage.Report {
		r, err := usage.New(e.pool).Report(testCtx(t), alice)
		if err != nil {
			t.Fatal(err)
		}
		return r
	}
	if r := report(); r.State != usage.StateNoReports {
		t.Fatalf("after heartbeats and a delivery without a reading: %+v", r)
	}
	if status, _ := e.post(c, "/v1/usage", map[string]any{"batches": []any{}, "collected": map[string]int{"id": 1, "through": 0}}); status != 200 {
		t.Fatalf("delivery after a reading: %d", status)
	}
	if r := report(); r.State != usage.StateConfirmed || r.LastReportAt == nil {
		t.Fatalf("after a reading: %+v", r)
	}
	_ = id
}

// ADR-0021 У4: access control does not go through the command queue. With
// the node's queue full, a change of rights still reaches the node and a
// lease is still issued.
func TestAFullCommandQueueDoesNotBlockAccessControl(t *testing.T) {
	e := newEnv(t)
	alice := e.grant("alice", "active", 1)
	a := e.agent("eu-1")
	if err := a.Sync(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	defer func(old int) { commands.MaxBacklog = old }(commands.MaxBacklog)
	commands.MaxBacklog = 2
	for range 2 {
		if _, err := e.cmds.Enqueue(testCtx(t), a.NodeID, commands.KindPing, json.RawMessage(`{"n":1}`), time.Hour); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := e.cmds.Enqueue(testCtx(t), a.NodeID, commands.KindPing, json.RawMessage(`{"n":9}`), time.Hour); err == nil {
		t.Fatal("the queue is not full")
	}
	bob := e.grant("bob", "active", 1)
	e.grant("alice", "revoked", 2)
	if err := a.Sync(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	e.inSync(a, bob)
	denied, err := a.RenewLeases(testCtx(t))
	if err != nil || len(denied) != 0 {
		t.Fatalf("leases with a full queue: %v %v", denied, err)
	}
	if state, _ := a.LeaseState(bob); state != "valid" {
		t.Fatalf("bob's lease: %s", state)
	}
	if state, _ := a.LeaseState(alice); state == "valid" {
		t.Fatal("the revoked right kept a lease")
	}
}
