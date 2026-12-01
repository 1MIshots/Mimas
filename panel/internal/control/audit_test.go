package control

import (
	"testing"

	"github.com/1mishots/mimas/panel/internal/audit"
)

// MIM-SEC-004 on the control endpoint: a node's final command result and a
// hello at another control epoch are audited with the node as the actor; a
// repeated acknowledgement is not a new record; heartbeats are not audited.
func TestNodeEventsAreAuditedWithTheNodeAsActor(t *testing.T) {
	e := newEnv(t)
	id, cert := e.streamingNode("eu-1")
	c := e.client(&cert, 0)
	cmd := e.queue(id, 1)
	if status, _ := e.post(c, "/v1/commands/poll", map[string]any{}); status != 200 {
		t.Fatalf("poll: %d", status)
	}
	ack := map[string]any{"acks": []map[string]any{{"command_id": cmd.ID, "seq": cmd.Seq, "state": "failed", "reason": "no such kind"}}}
	for range 2 { // the same final result twice
		if status, _ := e.post(c, "/v1/commands/ack", ack); status != 200 {
			t.Fatalf("ack: %d", status)
		}
	}
	if status, _ := e.post(c, "/v1/heartbeat", map[string]any{"protocol_version": 1, "agent_version": "0.1.0"}); status != 200 {
		t.Fatalf("heartbeat: %d", status)
	}
	if status, _ := e.post(c, "/v1/hello", map[string]any{"control_epoch": 5, "protocol_versions": []int{1}, "agent_version": "0.1.0"}); status != 409 {
		t.Fatalf("hello ahead: %d", status)
	}
	log := audit.New(e.pool)
	finished, err := log.List(testCtx(t), audit.Filter{Action: "command.finish"}, 0, 10)
	if err != nil || len(finished) != 1 || finished[0].Actor != (audit.Actor{Kind: audit.ActorNode, ID: id}) ||
		finished[0].Outcome != "failed" || finished[0].TargetID != cmd.ID {
		t.Fatalf("command result: %+v %v", finished, err)
	}
	mismatch, err := log.List(testCtx(t), audit.Filter{Action: "node.epoch_mismatch"}, 0, 10)
	if err != nil || len(mismatch) != 1 || mismatch[0].TargetID != id || string(mismatch[0].Details) != `{"node_epoch": 5, "panel_epoch": 1}` {
		t.Fatalf("epoch mismatch: %+v %v", mismatch, err)
	}
	all, err := log.List(testCtx(t), audit.Filter{TargetID: id}, 0, 100)
	if err != nil {
		t.Fatal(err)
	}
	for _, ev := range all {
		if ev.Action == "node.heartbeat" || ev.Action == "usage.deliver" {
			t.Fatalf("a frequent machine event is audited: %+v", ev)
		}
	}
}
