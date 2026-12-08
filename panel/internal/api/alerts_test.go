package api

import (
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/auth"
)

// ADR-0026 п. 9 (A2 step 10г-2) through HTTP: a recovery shows in "needs
// attention" for every role until an Administrator marks the occurrence it
// saw; an older view is refused with 409 alert_changed.
func TestARecoveryNeedsAttentionUntilAnAdministratorSawIt(t *testing.T) {
	e, _ := newSplitEnv(t)
	e.setUp()
	admin := e.login()
	if _, err := e.svc.CreateAdmin(testCtx(t), "read-only", password, auth.RoleReadOnly); err != nil {
		t.Fatal(err)
	}
	reader := e.sessionFor("read-only")
	r := e.expect(e.do("GET", "/api/v1/alerts", reader, nil), 200, "no alerts yet")
	if list, ok := r.body["alerts"].([]any); !ok || len(list) != 0 {
		t.Fatalf("an empty catalog must be an empty list: %s", r.raw)
	}

	recoverReadOnly := func() {
		t.Helper()
		token, err := e.svc.CreateRecoveryToken(testCtx(t), "read-only", time.Hour)
		if err != nil {
			t.Fatal(err)
		}
		e.expect(e.do("POST", "/api/v1/recovery", "", map[string]string{"recovery_token": token, "password": password}), 200, "recovery")
	}
	recoverReadOnly()
	r = e.expect(e.do("GET", "/api/v1/alerts", admin, nil), 200, "alerts")
	list := r.body["alerts"].([]any)
	if len(list) != 1 {
		t.Fatalf("alerts after a recovery: %s", r.raw)
	}
	alert := list[0].(map[string]any)
	if alert["code"] != "admin.recovered" || alert["severity"] != "critical" || alert["state"] != "open" || alert["occurrences"] != 1.0 ||
		alert["details"].(map[string]any)["username"] != "read-only" || alert["text"].(map[string]any)["ru"] == "" {
		t.Fatalf("the recovery alert: %s", r.raw)
	}
	id := alert["id"].(string)
	recoverReadOnly() // a second recovery before anyone looked

	// The read-only account sees it but cannot mark it.
	reader = e.sessionFor("read-only")
	e.expect(e.do("GET", "/api/v1/alerts", reader, nil), 200, "alerts for read-only")
	e.expect(e.do("POST", "/api/v1/alerts/"+id+"/acknowledge", reader, map[string]int{"occurrences": 2}), 403, "read-only acknowledges")
	// The administrator's view of one occurrence is out of date.
	r = e.expect(e.do("POST", "/api/v1/alerts/"+id+"/acknowledge", admin, map[string]int{"occurrences": 1}), 409, "an older view")
	if r.body["error"] != "alert_changed" {
		t.Fatalf("an older view: %s", r.raw)
	}
	e.expect(e.do("POST", "/api/v1/alerts/"+id+"/acknowledge", admin, map[string]int{"occurrences": 2}), 204, "acknowledge")
	r = e.expect(e.do("GET", "/api/v1/alerts", admin, nil), 200, "open alerts")
	if len(r.body["alerts"].([]any)) != 0 {
		t.Fatalf("still open: %s", r.raw)
	}
	r = e.expect(e.do("GET", "/api/v1/alerts?state=acknowledged", admin, nil), 200, "acknowledged alerts")
	if list := r.body["alerts"].([]any); len(list) != 1 || list[0].(map[string]any)["acknowledged_by"] == "" {
		t.Fatalf("acknowledged: %s", r.raw)
	}
	for _, bad := range []string{"?state=closed", "?after=nonsense", "?limit=0"} {
		r = e.expect(e.do("GET", "/api/v1/alerts"+bad, admin, nil), 400, bad)
		if r.body["error"] != "bad_request" {
			t.Fatalf("%s: %s", bad, r.raw)
		}
	}
	e.expect(e.do("POST", "/api/v1/alerts/00000000-0000-4000-8000-000000000001/acknowledge", admin, map[string]int{"occurrences": 1}), 404, "unknown alert")
	e.expect(e.do("POST", "/api/v1/alerts/"+id+"/acknowledge", admin, map[string]int{}), 400, "no occurrences")
}
