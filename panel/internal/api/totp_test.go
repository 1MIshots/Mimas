package api

import (
	"slices"
	"strings"
	"testing"

	"github.com/1mishots/mimas/panel/internal/auth"
)

// ADR-0023 п.10–11, 16 (A2 step 4) through HTTP.

// stageRefusal is the error a session of stage gets on a route that does
// not list its stage.
func stageRefusal(stage auth.Stage) string {
	switch stage {
	case auth.StageSecondFactor:
		return "second_factor_required"
	case auth.StageEnrollment, auth.StageRecovery:
		return "totp_enrollment_required"
	}
	return "forbidden"
}

// A restricted session reaches only the routes that list its stage; every
// other route refuses it before anything runs (403, and the code says what
// to do first). Checked for every route of the table.
func TestRestrictedSessionsReachOnlyTheirRoutes(t *testing.T) {
	e := newEnvWith(t, nil)
	e.setUp()
	enrolling := e.expect(e.do("POST", "/api/v1/sessions", "", map[string]string{"username": "admin", "password": password}), 201, "login").body
	if enrolling["stage"] != "enrollment" {
		t.Fatalf("first login: %v", enrolling)
	}
	e.login() // enables TOTP in another session; the first is revoked then
	waiting := e.expect(e.do("POST", "/api/v1/sessions", "", map[string]string{"username": "admin", "password": password}), 201, "login").body
	if waiting["stage"] != "second_factor" {
		t.Fatalf("login with TOTP: %v", waiting)
	}
	if _, err := e.pool.Exec(testCtx(t), `INSERT INTO mimas.admins (username, password_hash, role) VALUES ('fresh', (SELECT password_hash FROM mimas.admins WHERE username = 'admin'), 'operator')`); err != nil {
		t.Fatal(err)
	}
	fresh := e.expect(e.do("POST", "/api/v1/sessions", "", map[string]string{"username": "fresh", "password": password}), 201, "login").body
	sessions := map[auth.Stage]string{auth.StageSecondFactor: waiting["token"].(string), auth.StageEnrollment: fresh["token"].(string)}
	h := &handler{}
	for _, rt := range h.table(ClassAll) {
		if rt.public || rt.pattern == "DELETE /api/v1/sessions/current" {
			continue
		}
		method, path := concrete(rt.pattern)
		for stage, token := range sessions {
			var body any
			if method != "GET" && method != "DELETE" {
				body = "{}"
			}
			r := e.do(method, path, token, body)
			code, _ := r.body["error"].(string)
			if slices.Contains(rt.stages, stage) {
				if code == stageRefusal(stage) || code == "unauthenticated" || code == "forbidden" {
					t.Errorf("%s: a %s session is refused: %d %s", rt.pattern, stage, r.status, r.raw)
				}
			} else if r.status != 403 || code != stageRefusal(stage) {
				t.Errorf("%s: a %s session: %d %s", rt.pattern, stage, r.status, r.raw)
			}
		}
	}
	r := e.expect(e.do("GET", "/api/v1/whoami", sessions[auth.StageSecondFactor], nil), 200, "whoami")
	if r.body["stage"] != "second_factor" {
		t.Fatalf("whoami: %s", r.raw)
	}
	for stage, token := range sessions {
		e.expect(e.do("DELETE", "/api/v1/sessions/current", token, nil), 204, "logout of a "+string(stage)+" session")
	}
	if n := count(t, e, `SELECT count(*) FROM mimas.nodes`) + count(t, e, `SELECT count(*) FROM mimas.api_tokens`); n != 0 {
		t.Fatalf("restricted sessions created %d objects", n)
	}
}

// A browser login: the password step sets a restricted cookie; the code is
// a changing request, so it needs the CSRF checks; it ends with a new
// cookie and a new CSRF token, and the old cookie is no longer accepted.
func TestABrowserLoginFinishesWithANewCookie(t *testing.T) {
	e := newEnvWith(t, nil)
	e.setUp()
	e.login() // enables TOTP
	b := e.webPassword("admin")
	if b.stage != "second_factor" || b.csrf == "" {
		t.Fatalf("password step: %+v", b)
	}
	e.expect(e.request("GET", "/api/v1/nodes", nil, b.headers(nil)), 403, "a restricted cookie on a full route")
	r := e.request("POST", "/api/v1/sessions/current/second-factor", map[string]string{"code": e.code("admin")},
		b.headers(func(h map[string]string) { delete(h, csrfHeader) }))
	if r.status != 403 || r.body["error"] != "csrf_failed" {
		t.Fatalf("the code without the CSRF token: %d %s", r.status, r.raw)
	}
	r = e.request("POST", "/api/v1/sessions/current/second-factor", map[string]string{"code": e.code("admin")},
		b.headers(func(h map[string]string) { h["Origin"] = "http://localhost:3000" }))
	if r.status != 403 || r.body["error"] != "csrf_failed" {
		t.Fatalf("the code from another page: %d %s", r.status, r.raw)
	}
	r = e.expect(e.request("POST", "/api/v1/sessions/current/second-factor", map[string]string{"code": e.code("admin")}, b.headers(nil)),
		201, "second factor")
	full := e.cookieOf(r)
	if full.stage != "full" || full.cookie == b.cookie || full.csrf == b.csrf || full.csrf == "" {
		t.Fatalf("the full session: %+v after %+v", full, b)
	}
	if _, ok := r.body["token"]; ok {
		t.Fatalf("a cookie login put the session token in the body: %s", r.raw)
	}
	e.expect(e.request("GET", "/api/v1/whoami", nil, b.headers(nil)), 401, "the old cookie")
	e.expect(e.request("GET", "/api/v1/nodes", nil, full.headers(nil)), 200, "the new cookie")
}

// Scenario 1 of ADR-0023 with the program's confirmation: Operator and
// Read-only cannot close a needs_check command; an Administrator cannot
// either until this very session confirms with a TOTP code; a confirmation
// of another session does not count. Refusals change nothing.
func TestClosingNeedsCheckNeedsThisSessionsConfirmation(t *testing.T) {
	e := newEnvWith(t, nil)
	e.setUp()
	admin := e.login()
	other := e.sessionFor("admin")
	for _, role := range []auth.Role{auth.RoleOperator, auth.RoleReadOnly} {
		if _, err := e.svc.CreateAdmin(testCtx(t), strings.ReplaceAll(string(role), "_", "-"), password, role); err != nil {
			t.Fatal(err)
		}
	}
	operator, reader := e.sessionFor("operator"), e.sessionFor("read-only")
	e.confirm(operator, "operator")
	path, cmd := needsCheck(t, e, admin)
	body := map[string]any{"seq": 1, "state": "failed", "reason": "the node was rebuilt", "basis": "engine config checked by hand"}
	const changes = `SELECT count(*) FROM mimas.audit_events WHERE action <> 'session.confirm'`
	audits := count(t, e, changes)
	for name, session := range map[string]string{"operator": operator, "read-only": reader} {
		if r := e.do("POST", path, session, body); r.status != 403 || r.body["error"] != "forbidden" {
			t.Errorf("%s closes needs_check: %d %s", name, r.status, r.raw)
		}
	}
	if r := e.do("POST", path, admin, body); r.status != 403 || r.body["error"] != "confirmation_required" {
		t.Fatalf("an unconfirmed administrator: %d %s", r.status, r.raw)
	}
	e.confirm(other, "admin")
	if r := e.do("POST", path, admin, body); r.status != 403 || r.body["error"] != "confirmation_required" {
		t.Fatalf("a confirmation of another session counted: %d %s", r.status, r.raw)
	}
	if state := scalarString(t, e, `SELECT state FROM mimas.commands WHERE id = $1`, cmd); state != "needs_check" {
		t.Fatalf("state after refusals: %s", state)
	}
	if n := count(t, e, changes); n != audits {
		t.Fatalf("refusals wrote %d audit records", n-audits)
	}
	e.confirm(admin, "admin")
	e.expect(e.do("POST", path, admin, body), 200, "the confirmed administrator closes needs_check")
	var actor, outcome string
	if err := e.pool.QueryRow(testCtx(t), `SELECT actor_id, outcome FROM mimas.audit_events WHERE action = 'command.resolve'`).Scan(&actor, &outcome); err != nil {
		t.Fatal(err)
	}
	if actor != "admin" || outcome != "failed" {
		t.Fatalf("audit of the close: %q %q", actor, outcome)
	}
	// The confirmation lasts five minutes; after them it is asked again.
	if _, err := e.pool.Exec(testCtx(t), `UPDATE mimas.admin_sessions SET confirmed_until = now() - interval '1 second' WHERE stage = 'full'`); err != nil {
		t.Fatal(err)
	}
	if r := e.do("POST", "/api/v1/api-tokens", admin, map[string]any{"name": "x", "scopes": []string{"users:read"}, "expires_in": "1h"}); r.status != 403 ||
		r.body["error"] != "confirmation_required" {
		t.Fatalf("after five minutes: %d %s", r.status, r.raw)
	}
}

// The whole TOTP life through HTTP, with every secret kept out of the
// access log and the audit log: enabling, a login with a code, a recovery
// code, a new seed, new recovery codes, turning TOTP off.
func TestTOTPThroughTheAPIKeepsSecretsOutOfLogs(t *testing.T) {
	e := newEnvWith(t, nil)
	e.setUp()
	first := e.expect(e.do("POST", "/api/v1/sessions", "", map[string]string{"username": "admin", "password": password}), 201, "login").body["token"].(string)
	r := e.enroll("admin", first, nil)
	session := r.body["token"].(string)
	var secrets []string
	for _, c := range r.body["recovery_codes"].([]any) {
		secrets = append(secrets, c.(string))
	}
	key, _ := e.keys.Load("admin")
	secrets = append(secrets, key.(string))
	r = e.expect(e.do("GET", "/api/v1/me/totp", session, nil), 200, "status")
	if r.body["enabled"] != true || r.body["recovery_codes_left"] != float64(10) {
		t.Fatalf("status: %s", r.raw)
	}
	waiting := e.expect(e.do("POST", "/api/v1/sessions", "", map[string]string{"username": "admin", "password": password}), 201, "login").body["token"].(string)
	r = e.expect(e.do("POST", "/api/v1/sessions/current/second-factor", waiting, map[string]string{"recovery_code": secrets[0]}), 201, "recovery code")
	if r.body["stage"] != "recovery" {
		t.Fatalf("recovery: %s", r.raw)
	}
	r = e.enroll("admin", r.body["token"].(string), nil)
	session = r.body["token"].(string)
	key, _ = e.keys.Load("admin")
	secrets = append(secrets, key.(string))
	code := e.code("admin")
	secrets = append(secrets, `"`+code+`"`) // six digits alone may occur in any text
	e.expect(e.do("POST", "/api/v1/sessions/current/confirmation", session, map[string]string{"code": code}), 200, "confirm")
	r = e.expect(e.do("POST", "/api/v1/me/recovery-codes", session, nil), 201, "new recovery codes")
	for _, c := range r.body["recovery_codes"].([]any) {
		secrets = append(secrets, c.(string))
	}
	r = e.do("POST", "/api/v1/me/totp/disable", session, map[string]string{"password": password, "code": e.code("admin")})
	if r.status != 409 || r.body["error"] != "totp_required" {
		t.Fatalf("the last administrator turns TOTP off: %d %s", r.status, r.raw)
	}
	var audit string
	if err := e.pool.QueryRow(testCtx(t), `SELECT coalesce(json_agg(e), '[]')::text FROM mimas.audit_events e`).Scan(&audit); err != nil {
		t.Fatal(err)
	}
	for _, want := range []string{"totp.enable", "totp.recovery_code.use", "session.confirm", "totp.recovery_codes.replace"} {
		if !strings.Contains(audit, want) {
			t.Errorf("no %s in the audit log", want)
		}
	}
	logs := e.logs.String()
	for _, secret := range secrets {
		if strings.Contains(logs, secret) || strings.Contains(audit, secret) {
			t.Fatalf("a TOTP secret in the logs")
		}
	}
}
