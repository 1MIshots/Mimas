package api

import (
	"fmt"
	"slices"
	"strings"
	"testing"

	"github.com/jackc/pgx/v5"

	"github.com/1mishots/mimas/panel/internal/auth"
)

func putRight(e *env, token, id string, version int, state string) response {
	e.t.Helper()
	body := map[string]any{"event_id": fmt.Sprintf("e-%s-%d-%s", id, version, state), "version": version,
		"user_handle": "alice", "state": state}
	return e.do("PUT", "/api/v1/entitlements/"+id, token, body)
}

type claim struct {
	ExternalID string `json:"external_id"`
	Version    int    `json:"version"`
	State      string `json:"state"`
}

func confirmRights(e *env, token, restoreID string, rights ...claim) map[string]string {
	e.t.Helper()
	r := e.expect(e.do("POST", "/api/v1/reconciliation/confirm", token, map[string]any{"restore_id": restoreID, "rights": rights}),
		200, "confirm")
	out := map[string]string{}
	list, _ := r.body["results"].([]any)
	for _, item := range list {
		v := item.(map[string]any)
		out[v["external_id"].(string)] = v["result"].(string)
	}
	if len(out) != len(rights) {
		e.t.Fatalf("confirm: %s", r.raw)
	}
	return out
}

// unreconciled is the list a refused "reconciliation complete" names.
func unreconciled(e *env, token string) []string {
	e.t.Helper()
	r := e.expect(e.do("POST", "/api/v1/reconciliation/complete", token, map[string]any{"restore_id": advanceRestore}),
		409, "an incomplete reconciliation")
	if r.body["error"] != "reconciliation_incomplete" {
		e.t.Fatalf("complete: %s", r.raw)
	}
	var ids []string
	list, _ := r.body["rights"].([]any)
	for _, item := range list {
		ids = append(ids, item.(map[string]any)["external_id"].(string))
	}
	if r.body["unreconciled"] != float64(len(ids)) {
		e.t.Fatalf("the count: %s", r.raw)
	}
	return ids
}

func (e *env) ownerExec(sql string, args ...any) {
	e.t.Helper()
	owner, err := pgx.Connect(testCtx(e.t), e.owner)
	if err != nil {
		e.t.Fatal(err)
	}
	defer owner.Close(testCtx(e.t))
	if _, err := owner.Exec(testCtx(e.t), sql, args...); err != nil {
		e.t.Fatal(err)
	}
}

// ADR-0024 п. 7а, acceptance scenario 3 (A2 step 9е). The copy holds R1
// active at version 3, R2 active at 5 and R3 revoked at 2. After the copy
// the bot revoked R1 (version 4) and created R4; the restored panel knows
// neither. Sending again only the active rights is not a full
// reconciliation: a repeat of R2 is stale and R1 is still active in the
// panel. Each right that is not revoked needs an applied event or an
// explicit confirmation in this restore.
func TestOnlyAFullReconciliationCompletes(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	admin := e.login()
	bot := rightsToken(e, admin, "billing", auth.ScopeEntitlementsWrite, auth.ScopeEntitlementsRead)
	other := rightsToken(e, admin, "crm", auth.ScopeEntitlementsWrite, auth.ScopeEntitlementsRead)
	e.expect(putRight(e, bot, "R1", 3, "active"), 200, "R1")
	e.expect(putRight(e, bot, "R2", 5, "active"), 200, "R2")
	e.expect(putRight(e, bot, "R3", 2, "revoked"), 200, "R3")
	e.expect(putRight(e, bot, "R5", 1, "suspended"), 200, "a suspended right needs reconciling too")
	e.expect(putRight(e, other, "C1", 1, "active"), 200, "a right of another integration")

	// Outside recovery mode there is nothing to reconcile.
	r := e.expect(e.do("GET", "/api/v1/reconciliation", bot, nil), 200, "status outside the mode")
	if r.body["recovery_mode"] != false {
		t.Fatalf("outside the mode: %s", r.raw)
	}
	r = e.expect(e.do("POST", "/api/v1/reconciliation/complete", bot, map[string]any{"restore_id": advanceRestore}), 409, "outside")
	if r.body["error"] != "not_in_recovery" {
		t.Fatalf("outside the mode: %s", r.raw)
	}

	e.enterRecovery()
	r = e.expect(e.do("GET", "/api/v1/reconciliation", bot, nil), 200, "status")
	if r.body["recovery_mode"] != true || r.body["restore_id"] != advanceRestore || r.body["phase"] != float64(1) ||
		r.body["unreconciled"] != float64(3) || r.body["completed"] != false {
		t.Fatalf("status in phase 1: %s", r.raw)
	}
	// The bot sends its active rights again: R2 is stale, R4 is applied.
	e.expect(e.do("PUT", "/api/v1/entitlements/R2", bot, map[string]any{"event_id": "again-R2", "version": 5,
		"user_handle": "alice", "state": "active"}), 409, "R2 again")
	e.expect(putRight(e, bot, "R4", 1, "active"), 200, "R4")
	// Phase 1: the epoch is not accepted yet.
	r = e.expect(e.do("POST", "/api/v1/reconciliation/complete", bot, map[string]any{"restore_id": advanceRestore}), 409, "phase 1")
	if r.body["error"] != "reconciliation_too_early" {
		t.Fatalf("phase 1: %s", r.raw)
	}
	e.expect(e.do("POST", "/api/v1/recovery-mode/epoch-advance", admin,
		map[string]string{"epoch_advance": e.signedAdvance(strings.Repeat("2", 32), 3)}), 200, "advance")
	if got := unreconciled(e, bot); !slices.Equal(got, []string{"R1", "R2", "R5"}) {
		t.Fatalf("after sending the active rights: %v", got)
	}
	// Another restore_id is refused.
	r = e.expect(e.do("POST", "/api/v1/reconciliation/complete", bot, map[string]any{"restore_id": "00000000-0000-4000-8000-000000000000"}),
		409, "another restore")
	if r.body["error"] != "restore_mismatch" {
		t.Fatalf("another restore: %s", r.raw)
	}
	e.expect(e.do("POST", "/api/v1/reconciliation/confirm", bot, map[string]any{"restore_id": "00000000-0000-4000-8000-000000000000",
		"rights": []claim{{"R2", 5, "active"}}}), 409, "confirm for another restore")

	got := confirmRights(e, bot, advanceRestore, claim{"R2", 5, "active"}, claim{"R1", 2, "active"}, claim{"R9", 1, "active"},
		claim{"R3", 2, "active"}, claim{"C1", 1, "active"}, claim{"R5", 1, "suspended"})
	want := map[string]string{"R2": "confirmed", "R1": "conflict", "R9": "update_required", "R3": "conflict", "C1": "update_required",
		"R5": "confirmed"}
	if fmt.Sprint(got) != fmt.Sprint(want) {
		t.Fatalf("confirm: %v", got)
	}
	if got := unreconciled(e, bot); !slices.Equal(got, []string{"R1"}) {
		t.Fatalf("after confirming R2: %v", got)
	}
	if got := confirmRights(e, bot, advanceRestore, claim{"R1", 4, "revoked"}); got["R1"] != "update_required" {
		t.Fatalf("a newer version at the bot: %v", got)
	}
	e.expect(putRight(e, bot, "R1", 4, "revoked"), 200, "the revocation after the copy")
	if got := confirmRights(e, bot, advanceRestore, claim{"R1", 3, "active"}); got["R1"] != "conflict" {
		t.Fatalf("R1 as active at version 3: %v", got)
	}
	r = e.expect(e.do("POST", "/api/v1/reconciliation/complete", bot, map[string]any{"restore_id": advanceRestore}), 200, "complete")
	if r.body["completed"] != true {
		t.Fatalf("complete: %s", r.raw)
	}
	e.expect(e.do("POST", "/api/v1/reconciliation/complete", bot, map[string]any{"restore_id": advanceRestore}), 200, "again")
	var events int
	e.ownerQueryRow(`SELECT count(*) FROM mimas.audit_events WHERE action = 'reconciliation.completed'`, &events)
	if events != 1 {
		t.Fatalf("%d completion events", events)
	}
	// The other integration is reconciled on its own.
	r = e.expect(e.do("GET", "/api/v1/reconciliation", other, nil), 200, "the other integration")
	if r.body["unreconciled"] != float64(1) || r.body["completed"] != false {
		t.Fatalf("the other integration: %s", r.raw)
	}

	// The marks belong to this restore: another restore starts again.
	e.ownerExec(`UPDATE mimas.recovery_mode SET restore_id = gen_random_uuid()`)
	r = e.expect(e.do("GET", "/api/v1/reconciliation", bot, nil), 200, "after another restore")
	if r.body["unreconciled"] != float64(3) || r.body["completed"] != false {
		t.Fatalf("after another restore: %s", r.raw)
	}
}

func (e *env) ownerQueryRow(sql string, dest ...any) {
	e.t.Helper()
	owner, err := pgx.Connect(testCtx(e.t), e.owner)
	if err != nil {
		e.t.Fatal(err)
	}
	defer owner.Close(testCtx(e.t))
	if err := owner.QueryRow(testCtx(e.t), sql).Scan(dest...); err != nil {
		e.t.Fatal(err)
	}
}

// A confirmation is checked before anything is recorded.
func TestAConfirmationIsValidated(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	admin := e.login()
	bot := rightsToken(e, admin, "billing", auth.ScopeEntitlementsWrite, auth.ScopeEntitlementsRead)
	reader := rightsToken(e, admin, "billing", auth.ScopeEntitlementsRead)
	e.enterRecovery()
	many := make([]claim, 501)
	for i := range many {
		many[i] = claim{fmt.Sprintf("r-%d", i), 1, "active"}
	}
	for what, body := range map[string]any{
		"no rights":         map[string]any{"restore_id": advanceRestore, "rights": []claim{}},
		"over 500":          map[string]any{"restore_id": advanceRestore, "rights": many},
		"a bad state":       map[string]any{"restore_id": advanceRestore, "rights": []claim{{"R1", 1, "expired"}}},
		"version 0":         map[string]any{"restore_id": advanceRestore, "rights": []claim{{"R1", 0, "active"}}},
		"a bad external_id": map[string]any{"restore_id": advanceRestore, "rights": []claim{{"R 1", 1, "active"}}},
		"a repeated right":  map[string]any{"restore_id": advanceRestore, "rights": []claim{{"R1", 1, "active"}, {"R1", 1, "active"}}},
		"a bad restore_id":  map[string]any{"restore_id": "x", "rights": []claim{{"R1", 1, "active"}}},
	} {
		e.expect(e.do("POST", "/api/v1/reconciliation/confirm", bot, body), 400, what)
	}
	// 500 rights with the longest external_id fit in one confirmation.
	longest := make([]claim, 500)
	for i := range longest {
		longest[i] = claim{fmt.Sprintf("%0128d", i), 1, "active"}
	}
	r := e.expect(e.do("POST", "/api/v1/reconciliation/confirm", bot, map[string]any{"restore_id": advanceRestore, "rights": longest}),
		200, "500 rights")
	if list, _ := r.body["results"].([]any); len(list) != 500 {
		t.Fatalf("500 rights: %d results", len(list))
	}
	e.expect(e.do("POST", "/api/v1/reconciliation/confirm", reader, map[string]any{"restore_id": advanceRestore,
		"rights": []claim{{"R1", 1, "active"}}}), 403, "a read-only token")
	e.expect(e.do("POST", "/api/v1/reconciliation/complete", reader, map[string]any{"restore_id": advanceRestore}), 403, "a read-only token")
}
