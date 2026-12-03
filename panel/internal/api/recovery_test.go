package api

import (
	"strings"
	"testing"
	"time"
)

// ADR-0026 п. 9 (A2 step 10г) through HTTP: a recovery token from the host
// sets a new password on the admin listener; the old session ends, the next
// login enrolls TOTP again, and the token works once.
func TestRecoveryThroughTheAPI(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	session := e.login()
	token, err := e.svc.CreateRecoveryToken(testCtx(t), "admin", time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	const next = "the recovered password of the panel"
	r := e.expect(e.do("POST", "/api/v1/recovery", "", map[string]string{"recovery_token": token, "password": "short"}), 400, "weak password")
	if r.body["error"] != "bad_request" {
		t.Fatalf("weak password: %s", r.raw)
	}
	r = e.expect(e.do("POST", "/api/v1/recovery", "", map[string]string{"recovery_token": token, "password": next}), 200, "recovery")
	if r.body["username"] != "admin" || strings.Contains(r.raw, "mimas_ses_") {
		t.Fatalf("recovery reply: %s", r.raw)
	}
	e.expect(e.do("GET", "/api/v1/whoami", session, nil), 401, "a session from before the recovery")
	r = e.expect(e.do("POST", "/api/v1/sessions", "", map[string]string{"username": "admin", "password": next}), 201, "login after recovery")
	if r.body["stage"] != "enrollment" {
		t.Fatalf("login after recovery must enroll TOTP again: %s", r.raw)
	}
	r = e.expect(e.do("POST", "/api/v1/recovery", "", map[string]string{"recovery_token": token, "password": next}), 401, "a spent token")
	if r.body["error"] != "invalid_credentials" {
		t.Fatalf("a spent token: %s", r.raw)
	}
	// A session token is not a recovery token.
	e.expect(e.do("POST", "/api/v1/recovery", "", map[string]string{"recovery_token": session, "password": next}), 401, "a session as a token")
	e.expect(e.do("POST", "/api/v1/recovery", token, nil), 400, "no body")
	if strings.Contains(e.logs.String(), token) || strings.Contains(e.logs.String(), next) {
		t.Fatal("a secret reached the log")
	}
	if !strings.Contains(e.logs.String(), "administrator access recovered from the host") {
		t.Fatalf("no record of the recovery:\n%s", e.logs)
	}
}
