package api

import (
	"strings"
	"testing"
)

func TestAdministratorFinishesRecovery(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	admin := e.login()
	const path = "/api/v1/recovery-mode/finish"
	body := map[string]string{"restore_id": advanceRestore}
	refuse := func(id, code string) {
		t.Helper()
		r := e.expect(e.do("POST", path, admin, map[string]string{"restore_id": id}), 409, code)
		if r.body["error"] != code {
			t.Fatalf("want %s, got %s", code, r.raw)
		}
	}
	e.expect(e.do("POST", path, admin, map[string]string{}), 400, "missing restore")
	refuse(advanceRestore, "not_in_recovery")
	e.enterRecovery()
	refuse(advanceRestore, "epoch_not_advanced")
	e.ownerExec(`INSERT INTO mimas.alerts(code,severity,resource_kind,resource_id) VALUES
  ('panel.restored','warning','panel',$1),('panel.restored','warning','panel','previous')`, advanceRestore)
	var node string
	e.ownerQueryRow(`INSERT INTO mimas.nodes(name) VALUES ('missing') RETURNING id::text`, &node)
	e.expect(e.do("POST", "/api/v1/recovery-mode/epoch-advance", admin,
		map[string]string{"epoch_advance": e.signedAdvance(strings.Repeat("3", 32), 4)}), 200, "advance")
	refuse("00000000-0000-4000-8000-000000000000", "restore_mismatch")
	refuse(advanceRestore, "recovery_incomplete")
	r := e.expect(e.do("GET", "/api/v1/recovery-mode", admin, nil), 200, "report")
	if !strings.Contains(r.raw, `"pending_nodes":1`) || !strings.Contains(r.raw, `"epoch_ready":true`) {
		t.Fatal(r.raw)
	}
	e.expect(e.do("POST", "/api/v1/nodes/"+node+"/declare-unreachable", admin, map[string]string{"reason": "offline"}), 200, "declare")
	r = e.expect(e.do("POST", path, admin, body), 200, "finish")
	if r.body["finished"] != true || r.body["restore_id"] != advanceRestore {
		t.Fatal(r.raw)
	}
	refuse(advanceRestore, "not_in_recovery")
	r = e.expect(e.do("GET", "/api/v1/recovery-mode", admin, nil), 200, "after exit")
	if r.body["recovery_mode"] != nil || r.body["evidence"] != nil {
		t.Fatal(r.raw)
	}
	var resolved, events, open int
	e.ownerQueryRow(`SELECT
  (SELECT count(*) FROM mimas.alerts WHERE state='resolved' AND resource_id='`+advanceRestore+`'),
  (SELECT count(*) FROM mimas.audit_events WHERE action='panel.recovery_finished' AND actor_kind='admin'),
  (SELECT count(*) FROM mimas.alerts WHERE state='open' AND (resource_id='previous' OR code='node.unreachable'))`, &resolved, &events, &open)
	if resolved != 1 || events != 1 || open != 2 {
		t.Fatalf("resolved %d events %d open %d", resolved, events, open)
	}
}
