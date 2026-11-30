package control

import (
	"testing"
	"time"
)

// ADR-0014 over the control endpoint: enrollment tells the node its epoch,
// every reply carries it, and a node that reports another epoch is refused
// everything until the epochs agree.
func TestANodeAtAnotherEpochIsRefusedEverything(t *testing.T) {
	e := newEnvTiming(t, fastTiming)
	alice := e.grant("alice", "active", 1)
	id, cert := e.streamingNode("eu-1")
	c := e.client(&cert, 0)
	e.queue(id, 1)
	if status, out := e.post(c, "/v1/commands/poll", map[string]any{}); status != 200 || out["control_epoch"].(float64) != 1 {
		t.Fatalf("poll: %d %v", status, out)
	}
	if status, out := e.post(c, "/v1/access/pull", map[string]any{"engine_instance": "xray", "seq": 0}); status != 200 || out["control_epoch"].(float64) != 1 {
		t.Fatalf("pull: %d %v", status, out)
	}
	hello := func(epoch int) (int, map[string]any) {
		return e.post(c, "/v1/hello", map[string]any{"control_epoch": epoch, "protocol_versions": []int{1}, "agent_version": "0.1.0", "command_kinds": []string{"ping"}})
	}
	if status, out := hello(2); status != 409 || out["error"] != "epoch_ahead" {
		t.Fatalf("hello ahead: %d %v", status, out)
	}
	for path, body := range map[string]map[string]any{
		"/v1/heartbeat":      {"protocol_version": 1, "agent_version": "0.1.0"},
		"/v1/commands/poll":  {},
		"/v1/access/pull":    {"engine_instance": "xray", "seq": 0},
		"/v1/usage":          {"batches": []any{}},
		"/v1/leases":         {"engine_instance": "xray", "rights": []map[string]any{{"entitlement_id": alice, "version": 1}}},
		"/v1/access/applied": {"engine_instance": "xray", "seq": 1, "hash": "0000000000000000000000000000000000000000000000000000000000000000"},
		"/v1/commands/ack":   {"acks": []any{}},
	} {
		status, out := e.post(c, path, body)
		if path == "/v1/commands/ack" && status == 200 {
			continue // no acknowledgement to refuse: an empty list changes nothing
		}
		if status != 409 || out["error"] != "epoch_ahead" {
			t.Errorf("%s at another epoch: %d %v", path, status, out)
		}
	}
	s := e.openStream(&cert)
	if reason := s.ended(3 * time.Second); reason != "epoch_ahead" {
		t.Fatalf("stream at another epoch: %q", reason)
	}
	if status, out := hello(0); status != 400 {
		t.Fatalf("hello without an epoch: %d %v", status, out)
	}
	if status, out := hello(1); status != 200 || out["control_epoch"].(float64) != 1 {
		t.Fatalf("hello at the panel's epoch: %d %v", status, out)
	}
	if status, _ := e.post(c, "/v1/commands/poll", map[string]any{}); status != 200 {
		t.Fatalf("served again: %d", status)
	}
}

// AuthorizationLeases over mTLS: issued for the node's rights, refused with
// reasons, carried at the panel's epoch.
func TestLeasesOverTheControlEndpoint(t *testing.T) {
	e := newEnv(t)
	alice, bob := e.grant("alice", "active", 1), e.grant("bob", "active", 1)
	a := e.agent("eu-1")
	if err := a.Sync(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	denied, err := a.RenewLeases(testCtx(t))
	if err != nil || len(denied) != 0 {
		t.Fatalf("renew: %v %v", denied, err)
	}
	for _, r := range []string{alice, bob} {
		if state, left := a.LeaseState(r); state != "valid" || left < 59*time.Minute {
			t.Fatalf("lease of %s: %s %v", r, state, left)
		}
	}
	e.grant("bob", "revoked", 2)
	// Before the agent applies the new Access State it still asks for bob at
	// version 1: refused, and its lease is dropped.
	denied, err = a.RenewLeases(testCtx(t))
	if err != nil || len(denied) != 1 || denied[0].EntitlementID != bob || denied[0].Reason != "revoked" {
		t.Fatalf("after revocation: %v %v", denied, err)
	}
	if state, _ := a.LeaseState(bob); state != "none" {
		t.Fatalf("bob's lease after a refusal: %s", state)
	}
	if status, _ := e.post(e.client(nil, 0), "/v1/leases", map[string]any{"engine_instance": "xray", "rights": []any{}}); status != 401 {
		t.Fatalf("without a certificate: %d", status)
	}
}
