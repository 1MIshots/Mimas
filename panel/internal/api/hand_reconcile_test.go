package api

import (
	"net/url"
	"strings"
	"testing"

	"github.com/1mishots/mimas/panel/internal/auth"
)

// pendingRights lists the unreconciled rights as an administrator sees them.
func pendingRights(e *env, session, query string) (ids map[string]string, next any, total any) {
	e.t.Helper()
	r := e.expect(e.do("GET", "/api/v1/recovery-mode/rights"+query, session, nil), 200, "the unreconciled rights")
	ids = map[string]string{}
	list, _ := r.body["rights"].([]any)
	for _, item := range list {
		v := item.(map[string]any)
		ids[v["integration"].(string)+"/"+v["external_id"].(string)] = v["id"].(string)
	}
	return ids, r.body["next_after"], r.body["unreconciled"]
}

// ADR-0024 п. 7, п. 7а (A2 step 9е-2): the owner's bot does not know the
// reconciliation protocol, so an Administrator confirms the rights by hand:
// from the list of unreconciled rights, one right at a time, naming the
// version seen and a reason, with a fresh confirmation (the route matrix).
// There is no "everything at once".
func TestAnAdministratorConfirmsRightsOneByOne(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	admin := e.login()
	bot := rightsToken(e, admin, "billing", auth.ScopeEntitlementsWrite, auth.ScopeEntitlementsRead)
	crm := rightsToken(e, admin, "crm", auth.ScopeEntitlementsWrite, auth.ScopeEntitlementsRead)
	e.expect(putRight(e, bot, "R1", 3, "active"), 200, "R1")
	e.expect(putRight(e, bot, "R2", 1, "suspended"), 200, "R2")
	e.expect(putRight(e, bot, "R3", 2, "revoked"), 200, "R3")
	e.expect(putRight(e, crm, "C1", 1, "active"), 200, "C1")
	confirm := func(id string, body map[string]any) response {
		return e.do("POST", "/api/v1/recovery-mode/rights/"+id+"/confirm", admin, body)
	}

	r := e.expect(e.do("GET", "/api/v1/recovery-mode/rights", admin, nil), 409, "outside the mode")
	if r.body["error"] != "not_in_recovery" {
		t.Fatalf("outside the mode: %s", r.raw)
	}
	e.enterRecovery()
	ids, next, total := pendingRights(e, admin, "")
	if len(ids) != 3 || ids["billing/R1"] == "" || ids["billing/R2"] == "" || ids["crm/C1"] == "" || next != nil || total != float64(3) {
		t.Fatalf("the list: %v %v %v", ids, next, total)
	}
	first, next, _ := pendingRights(e, admin, "?limit=2")
	if len(first) != 2 || next == nil {
		t.Fatalf("the first page: %v %v", first, next)
	}
	rest, next, _ := pendingRights(e, admin, "?limit=2&after="+url.QueryEscape(next.(string)))
	if len(rest) != 1 || next != nil {
		t.Fatalf("the second page: %v %v", rest, next)
	}
	for k := range rest {
		if _, twice := first[k]; twice {
			t.Fatalf("%s on both pages", k)
		}
	}

	reason := "checked against the bot's panel by hand"
	r1 := ids["billing/R1"]
	e.expect(confirm(r1, map[string]any{"version": 3}), 400, "no reason")
	e.expect(confirm(r1, map[string]any{"version": 3, "reason": strings.Repeat("x", 501)}), 400, "a long reason")
	e.expect(confirm(r1, map[string]any{"version": 0, "reason": reason}), 400, "no version")
	e.expect(confirm("x", map[string]any{"version": 3, "reason": reason}), 400, "a bad id")
	e.expect(confirm("00000000-0000-4000-8000-000000000000", map[string]any{"version": 1, "reason": reason}), 404, "no such right")
	r = e.expect(confirm(r1, map[string]any{"version": 2, "reason": reason}), 409, "another version than the right's")
	if r.body["error"] != "conflict" || !strings.Contains(r.raw, "version 3") {
		t.Fatalf("another version: %s", r.raw)
	}
	var r3 string
	if err := e.pool.QueryRow(testCtx(t), `SELECT id FROM mimas.entitlements WHERE external_id = 'R3'`).Scan(&r3); err != nil {
		t.Fatal(err)
	}
	e.expect(confirm(r3, map[string]any{"version": 2, "reason": reason}), 409, "a revoked right")

	r = e.expect(confirm(r1, map[string]any{"version": 3, "reason": reason}), 200, "confirm R1")
	if r.body["confirmed"] != true || r.body["already"] != false {
		t.Fatalf("confirm: %s", r.raw)
	}
	r = e.expect(confirm(r1, map[string]any{"version": 3, "reason": reason}), 200, "again")
	if r.body["already"] != true {
		t.Fatalf("again: %s", r.raw)
	}
	var events int
	var actor, details string
	e.ownerQueryRow(`SELECT count(*), max(actor_id), max(details::text) FROM mimas.audit_events
		WHERE action = 'reconciliation.confirmed_by_hand'`, &events, &actor, &details)
	if events != 1 || actor == "" || !strings.Contains(details, reason) || !strings.Contains(details, `"external_id": "R1"`) {
		t.Fatalf("the audit: %d %q %s", events, actor, details)
	}
	if ids, _, total := pendingRights(e, admin, ""); len(ids) != 2 || ids["billing/R1"] != "" || total != float64(2) {
		t.Fatalf("after confirming R1: %v %v", ids, total)
	}
	// The bot sees the hand confirmation, and completes once nothing is left.
	r = e.expect(e.do("GET", "/api/v1/reconciliation", bot, nil), 200, "the bot's status")
	if r.body["unreconciled"] != float64(1) {
		t.Fatalf("the bot's status: %s", r.raw)
	}
	e.expect(confirm(ids["billing/R2"], map[string]any{"version": 1, "reason": reason}), 200, "confirm R2")
	e.expect(e.do("POST", "/api/v1/recovery-mode/epoch-advance", admin,
		map[string]string{"epoch_advance": e.signedAdvance(strings.Repeat("3", 32), 3)}), 200, "advance")
	e.expect(e.do("POST", "/api/v1/reconciliation/complete", bot, map[string]any{"restore_id": advanceRestore}), 200, "complete")
	if ids, _, _ := pendingRights(e, admin, ""); len(ids) != 1 || ids["crm/C1"] == "" {
		t.Fatalf("left: %v", ids)
	}
	// Another restore starts again.
	e.ownerExec(`UPDATE mimas.recovery_mode SET restore_id = gen_random_uuid()`)
	if ids, _, _ := pendingRights(e, admin, ""); len(ids) != 3 {
		t.Fatalf("after another restore: %v", ids)
	}
}
