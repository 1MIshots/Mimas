package api

import (
	"strings"
	"testing"
)

// ADR-0024 п. 7 (A2 step 9ж): an Administrator with a fresh confirmation
// (the route matrix) declares a silent node unreachable, in phase 2 only,
// with a reason. The recovery report and "needs attention" show it.
func TestAnAdministratorDeclaresANodeUnreachable(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	admin := e.login()
	var node string
	e.ownerQueryRow(`INSERT INTO mimas.nodes (name) VALUES ('eu-1') RETURNING id::text`, &node)
	path := "/api/v1/nodes/" + node + "/declare-unreachable"
	reason := map[string]any{"reason": "the server is off since the restore"}

	r := e.expect(e.do("POST", path, admin, reason), 409, "outside the mode")
	if r.body["error"] != "not_in_recovery" {
		t.Fatalf("outside the mode: %s", r.raw)
	}
	e.enterRecovery()
	r = e.expect(e.do("POST", path, admin, reason), 409, "phase 1")
	if r.body["error"] != "epoch_not_advanced" {
		t.Fatalf("phase 1: %s", r.raw)
	}
	e.expect(e.do("POST", "/api/v1/recovery-mode/epoch-advance", admin,
		map[string]string{"epoch_advance": e.signedAdvance(strings.Repeat("4", 32), 3)}), 200, "advance")
	e.expect(e.do("POST", path, admin, map[string]any{"reason": ""}), 400, "no reason")
	e.expect(e.do("POST", "/api/v1/nodes/00000000-0000-4000-8000-000000000000/declare-unreachable", admin, reason), 404, "no such node")
	r = e.expect(e.do("POST", path, admin, reason), 200, "declare")
	if r.body["declared"] != true || r.body["already"] != false || r.body["leases_until"] != nil || r.body["uncertain_rights"] != float64(0) {
		t.Fatalf("declare: %s", r.raw)
	}
	r = e.expect(e.do("POST", path, admin, reason), 200, "again")
	if r.body["already"] != true {
		t.Fatalf("again: %s", r.raw)
	}

	r = e.expect(e.do("GET", "/api/v1/recovery-mode", admin, nil), 200, "the report")
	evidence, _ := r.body["evidence"].(map[string]any)
	nodes, _ := evidence["nodes"].([]any)
	if len(nodes) != 1 {
		t.Fatalf("the report: %s", r.raw)
	}
	declared, _ := nodes[0].(map[string]any)["unreachable"].(map[string]any)
	if declared["reason"] != reason["reason"] || declared["declared_at"] == nil {
		t.Fatalf("the report: %s", r.raw)
	}
	r = e.expect(e.do("GET", "/api/v1/alerts", admin, nil), 200, "alerts")
	if !strings.Contains(r.raw, `"code":"node.unreachable"`) || !strings.Contains(r.raw, node) {
		t.Fatalf("alerts: %s", r.raw)
	}
}
