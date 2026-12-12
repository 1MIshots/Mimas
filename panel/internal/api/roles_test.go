package api

import (
	"slices"
	"strings"
	"testing"

	"github.com/1mishots/mimas/panel/internal/auth"
	"github.com/1mishots/mimas/panel/internal/commands"
)

// ADR-0023 п.2–3, В2-а, scenarios 1–2: the route matrix. The expectation is
// written here independently of routes.go: a route added to the program
// without a row here, a row changed there, or a guard that does not enforce
// the table fails these tests.

type want struct {
	public                        bool
	administrator, operator, read bool
	token                         string // "" none, anyToken, or the scope
	confirm                       bool
	stages                        []auth.Stage // nil: a full session only
	adminListener                 bool         // only a separate admin listener serves it, not the single A1 one
}

// full: a full session may call the route (every caller of the matrix test
// has one).
func (w want) full() bool { return w.stages == nil || slices.Contains(w.stages, auth.StageFull) }

var (
	all       = want{administrator: true, operator: true, read: true}
	writers   = want{administrator: true, operator: true}
	adminOnly = want{administrator: true}
)

func with(w want, f func(*want)) want { f(&w); return w }

var wantMatrix = map[string]want{
	"POST /api/v1/setup":                          {public: true},
	"POST /api/v1/recovery":                       {public: true, adminListener: true},
	"POST /api/v1/sessions":                       {public: true},
	"DELETE /api/v1/sessions/current":             with(all, func(w *want) { w.stages = auth.Stages() }),
	"POST /api/v1/sessions/current/second-factor": with(all, func(w *want) { w.stages = []auth.Stage{auth.StageSecondFactor} }),
	"POST /api/v1/sessions/current/confirmation":  all,
	"GET /api/v1/whoami":                          with(all, func(w *want) { w.token, w.stages = anyToken, auth.Stages() }),
	"PUT /api/v1/me/password":                     all,
	"GET /api/v1/me/totp":                         all,
	"POST /api/v1/me/totp/enrollment": with(all, func(w *want) {
		w.confirm, w.stages = true, []auth.Stage{auth.StageEnrollment, auth.StageRecovery, auth.StageFull}
	}),
	"POST /api/v1/me/totp/enrollment/confirm": with(all, func(w *want) {
		w.stages = []auth.Stage{auth.StageEnrollment, auth.StageRecovery, auth.StageFull}
	}),
	"POST /api/v1/me/totp/disable":                          all,
	"POST /api/v1/me/recovery-codes":                        with(all, func(w *want) { w.confirm = true }),
	"GET /api/v1/admins":                                    adminOnly,
	"POST /api/v1/admins":                                   with(adminOnly, func(w *want) { w.confirm = true }),
	"PATCH /api/v1/admins/{id}":                             with(adminOnly, func(w *want) { w.confirm = true }),
	"POST /api/v1/api-tokens":                               with(adminOnly, func(w *want) { w.confirm = true }),
	"GET /api/v1/api-tokens":                                adminOnly,
	"DELETE /api/v1/api-tokens/{id}":                        with(adminOnly, func(w *want) { w.confirm = true }),
	"GET /api/v1/users":                                     with(all, func(w *want) { w.token = auth.ScopeUsersRead }),
	"GET /api/v1/audit":                                     all,
	"GET /api/v1/alerts":                                    all,
	"GET /api/v1/recovery-mode":                             all,
	"POST /api/v1/recovery-mode/finish":                     with(adminOnly, func(w *want) { w.confirm = true }),
	"GET /api/v1/recovery-mode/rights":                      all,
	"POST /api/v1/recovery-mode/rights/{id}/confirm":        with(adminOnly, func(w *want) { w.confirm = true }),
	"POST /api/v1/alerts/{id}/acknowledge":                  adminOnly,
	"POST /api/v1/recovery-mode/epoch-advance":              with(adminOnly, func(w *want) { w.confirm = true }),
	"POST /api/v1/audit/export":                             with(adminOnly, func(w *want) { w.confirm = true }),
	"PUT /api/v1/entitlements/{external_id}":                {token: auth.ScopeEntitlementsWrite},
	"GET /api/v1/entitlements/{external_id}":                {token: auth.ScopeEntitlementsRead},
	"GET /api/v1/entitlements":                              {token: auth.ScopeEntitlementsRead},
	"GET /api/v1/entitlements/{external_id}/usage":          {token: auth.ScopeEntitlementsRead},
	"GET /api/v1/reconciliation":                            {token: auth.ScopeEntitlementsRead},
	"POST /api/v1/reconciliation/confirm":                   {token: auth.ScopeEntitlementsWrite},
	"POST /api/v1/reconciliation/complete":                  {token: auth.ScopeEntitlementsWrite},
	"POST /api/v1/nodes":                                    writers,
	"GET /api/v1/nodes":                                     all,
	"POST /api/v1/nodes/{id}/enrollment-tokens":             writers,
	"DELETE /api/v1/nodes/{id}/certificate":                 writers,
	"POST /api/v1/nodes/{id}/commands":                      writers,
	"GET /api/v1/nodes/{id}/commands":                       all,
	"POST /api/v1/nodes/{id}/commands/{command_id}/resolve": with(adminOnly, func(w *want) { w.confirm = true }),
	"GET /api/v1/nodes/{id}/access":                         all,
	"POST /api/v1/nodes/{id}/declare-unreachable":           with(adminOnly, func(w *want) { w.confirm = true }),

	"GET /api/v1/admin/integrations/{integration}/entitlements":                     all,
	"GET /api/v1/admin/integrations/{integration}/entitlements/{external_id}":       all,
	"GET /api/v1/admin/integrations/{integration}/entitlements/{external_id}/usage": all,
}

func (w want) roleAllowed(r auth.Role) bool {
	switch r {
	case auth.RoleAdministrator:
		return w.administrator
	case auth.RoleOperator:
		return w.operator
	case auth.RoleReadOnly:
		return w.read
	}
	return false
}

func TestTheRouteTableMatchesTheExpectedMatrix(t *testing.T) {
	h := &handler{}
	seen := map[string]bool{}
	routes := h.table(ClassAll)
	single := map[string]bool{}
	for _, rt := range routes {
		single[rt.pattern] = true
	}
	for _, rt := range h.table(ClassAdmin) {
		if !single[rt.pattern] {
			routes = append(routes, rt)
		}
	}
	for _, rt := range routes {
		w, ok := wantMatrix[rt.pattern]
		if !ok {
			t.Errorf("route %s has no row in the expected matrix", rt.pattern)
			continue
		}
		seen[rt.pattern] = true
		for _, role := range auth.Roles() {
			if slices.Contains(rt.roles, role) != w.roleAllowed(role) {
				t.Errorf("%s: role %s allowed %v, want %v", rt.pattern, role, slices.Contains(rt.roles, role), w.roleAllowed(role))
			}
		}
		if single[rt.pattern] == w.adminListener {
			t.Errorf("%s: served by the single listener %v, want %v", rt.pattern, single[rt.pattern], !w.adminListener)
		}
		if rt.tokens != w.token || rt.public != w.public || rt.confirm != w.confirm {
			t.Errorf("%s: tokens %q public %v confirm %v, want %q %v %v", rt.pattern, rt.tokens, rt.public, rt.confirm, w.token, w.public, w.confirm)
		}
		for _, stage := range auth.Stages() {
			got := rt.stageAllowed(auth.Principal{Kind: auth.KindSession, Stage: stage})
			if wanted := w.stages == nil && stage == auth.StageFull || slices.Contains(w.stages, stage); got != wanted {
				t.Errorf("%s: stage %s allowed %v, want %v", rt.pattern, stage, got, wanted)
			}
		}
	}
	for pattern := range wantMatrix {
		if !seen[pattern] {
			t.Errorf("expected route %s is not served", pattern)
		}
	}
}

type caller struct {
	name   string
	role   auth.Role // empty: not a session
	bearer string
	token  bool // an API token with every scope and an integration
}

func callers(t *testing.T, e *env) []caller {
	t.Helper()
	e.setUp()
	admin := e.login()
	out := []caller{{name: "anonymous"}, {name: "administrator", role: auth.RoleAdministrator, bearer: admin}}
	for _, role := range []auth.Role{auth.RoleOperator, auth.RoleReadOnly} {
		name := strings.ReplaceAll(string(role), "_", "-")
		if _, err := e.svc.CreateAdmin(testCtx(t), name, password, role); err != nil {
			t.Fatal(err)
		}
		out = append(out, caller{name: name, role: role, bearer: e.sessionFor(name)})
	}
	_, token := e.apiToken(admin, auth.Scopes()...)
	return append(out, caller{name: "api token", bearer: token, token: true})
}

func concrete(pattern string) (method, path string) {
	method, path, _ = strings.Cut(pattern, " ")
	path = strings.NewReplacer("{id}", "00000000-0000-4000-8000-000000000001", "{command_id}", "00000000-0000-4000-8000-000000000002",
		"{external_id}", "nobody", "{integration}", "billing").Replace(path)
	return method, path
}

// Every route × every caller through HTTP: a caller the table refuses gets
// 403 forbidden (401 without credentials); an allowed one never does.
func TestEveryRouteRefusesExactlyTheCallersTheMatrixRefuses(t *testing.T) {
	e := newEnv(t)
	who := callers(t, e)
	for pattern, w := range wantMatrix {
		if w.adminListener {
			continue // not on this single listener: TestRecoveryIsServedOnlyByASeparateAdminListener
		}
		method, path := concrete(pattern)
		for _, c := range who {
			bearer := c.bearer
			if pattern == "DELETE /api/v1/sessions/current" && c.role != "" {
				// Logging out ends the caller's session: use a fresh one.
				name := map[auth.Role]string{auth.RoleAdministrator: "admin", auth.RoleOperator: "operator", auth.RoleReadOnly: "read-only"}[c.role]
				bearer = e.sessionFor(name)
			}
			var body any
			if method != "GET" && method != "DELETE" {
				body = "{}"
			}
			r := e.do(method, path, bearer, body)
			allowed := w.public || (c.role != "" && w.roleAllowed(c.role) && w.full()) || (c.token && w.token != "")
			switch {
			case c.name == "anonymous" && !w.public:
				if r.status != 401 {
					t.Errorf("%s anonymous: %d %s", pattern, r.status, r.raw)
				}
			case !allowed:
				if r.status != 403 || r.body["error"] != "forbidden" {
					t.Errorf("%s %s: want 403 forbidden, got %d %s", pattern, c.name, r.status, r.raw)
				}
			default:
				// A public route may answer 401 invalid_credentials to the
				// dummy body; no allowed caller is refused as a caller.
				if code := r.body["error"]; code == "forbidden" || code == "unauthenticated" || code == "confirmation_required" {
					t.Errorf("%s %s: allowed caller refused: %d %s", pattern, c.name, r.status, r.raw)
				}
			}
		}
	}
}

// The program's confirmer (the auth service): without a TOTP confirmation of
// the session every dangerous operation is refused before anything changes
// (ADR-0023 п.16).
func TestDangerousOperationsAreRefusedWithoutAConfirmation(t *testing.T) {
	e := newEnvWith(t, nil)
	e.setUp()
	session := e.login()
	before := count(t, e, `SELECT count(*) FROM mimas.audit_events`)
	for pattern, w := range wantMatrix {
		if !w.confirm {
			continue
		}
		method, path := concrete(pattern)
		var body any
		if method != "DELETE" {
			body = "{}"
		}
		r := e.do(method, path, session, body)
		if r.status != 403 || r.body["error"] != "confirmation_required" {
			t.Errorf("%s without confirmation: %d %s", pattern, r.status, r.raw)
		}
	}
	if n := count(t, e, `SELECT count(*) FROM mimas.audit_events`); n != before {
		t.Fatalf("refused operations wrote %d audit records", n-before)
	}
	if n := count(t, e, `SELECT count(*) FROM mimas.admins`); n != 1 {
		t.Fatalf("%d accounts", n)
	}
}

func count(t *testing.T, e *env, query string, args ...any) int {
	t.Helper()
	var n int
	if err := e.pool.QueryRow(testCtx(t), query, args...).Scan(&n); err != nil {
		t.Fatal(err)
	}
	return n
}

// needsCheck queues a command and lets it reach needs_check.
func needsCheck(t *testing.T, e *env, session string) (path string, cmd string) {
	t.Helper()
	id := e.expect(e.do("POST", "/api/v1/nodes", session, map[string]string{"name": "eu-1"}), 201, "create node").body["id"].(string)
	if _, err := e.pool.Exec(testCtx(t), `UPDATE mimas.nodes SET command_kinds = ARRAY['ping']`); err != nil {
		t.Fatal(err)
	}
	cmd = e.expect(e.do("POST", "/api/v1/nodes/"+id+"/commands", session,
		map[string]any{"kind": "ping", "payload": map[string]int{"n": 1}, "deadline_in": "10m"}), 201, "queue").body["id"].(string)
	store := commands.New(e.pool)
	if _, _, err := store.Poll(testCtx(t), id); err != nil {
		t.Fatal(err)
	}
	if _, err := e.pool.Exec(testCtx(t), `UPDATE mimas.commands SET deadline = now() - interval '1 second',
		created_at = now() - interval '2 seconds' WHERE id = $1`, cmd); err != nil {
		t.Fatal(err)
	}
	if err := store.ExpireDue(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	return "/api/v1/nodes/" + id + "/commands/" + cmd + "/resolve", cmd
}

// Scenario 1 of ADR-0023 and §12.1: Operator and Read-only cannot close a
// needs_check command; the command and the log do not change. An
// Administrator with a confirmation can, and the log names the author and
// the outcome.
func TestOnlyAConfirmedAdministratorClosesNeedsCheck(t *testing.T) {
	e := newEnv(t)
	who := callers(t, e)
	session := who[1].bearer
	path, cmd := needsCheck(t, e, session)
	body := map[string]any{"seq": 1, "state": "failed", "reason": "the node was rebuilt", "basis": "engine config checked by hand"}
	audits := count(t, e, `SELECT count(*) FROM mimas.audit_events`)
	for _, c := range who {
		if c.role == auth.RoleOperator || c.role == auth.RoleReadOnly {
			e.expect(e.do("POST", path, c.bearer, body), 403, c.name+" closes needs_check")
		}
	}
	if state := scalarString(t, e, `SELECT state FROM mimas.commands WHERE id = $1`, cmd); state != "needs_check" {
		t.Fatalf("state after refused closes: %s", state)
	}
	if n := count(t, e, `SELECT count(*) FROM mimas.audit_events`); n != audits {
		t.Fatalf("refused closes wrote %d audit records", n-audits)
	}
	e.expect(e.do("POST", path, session, body), 200, "administrator closes needs_check")
	var actor, state string
	if err := e.pool.QueryRow(testCtx(t), `SELECT actor_id, outcome FROM mimas.audit_events WHERE action = 'command.resolve'`).
		Scan(&actor, &state); err != nil {
		t.Fatal(err)
	}
	if actor != "admin" || state != "failed" {
		t.Fatalf("audit of the close: actor %q state %q", actor, state)
	}
}

func scalarString(t *testing.T, e *env, query string, args ...any) string {
	t.Helper()
	var s string
	if err := e.pool.QueryRow(testCtx(t), query, args...).Scan(&s); err != nil {
		t.Fatal(err)
	}
	return s
}

// §12.1 «компрометация админки»: a forbidden operation answers 403 and
// changes nothing — Read-only creating a node, Operator creating an account.
func TestAForbiddenOperationChangesNothing(t *testing.T) {
	e := newEnv(t)
	who := callers(t, e)
	audits := count(t, e, `SELECT count(*) FROM mimas.audit_events`)
	for _, c := range who {
		switch c.role {
		case auth.RoleReadOnly:
			e.expect(e.do("POST", "/api/v1/nodes", c.bearer, map[string]string{"name": "eu-9"}), 403, "read-only creates a node")
		case auth.RoleOperator:
			e.expect(e.do("POST", "/api/v1/admins", c.bearer, map[string]string{"username": "mallory", "password": password, "role": "administrator"}),
				403, "operator creates an account")
			e.expect(e.do("PATCH", "/api/v1/admins/"+adminID(t, e, "operator"), c.bearer, map[string]string{"role": "administrator"}),
				403, "operator promotes itself")
		}
	}
	if n := count(t, e, `SELECT count(*) FROM mimas.nodes`); n != 0 {
		t.Fatalf("%d nodes", n)
	}
	if n := count(t, e, `SELECT count(*) FROM mimas.admins WHERE username = 'mallory' OR (username = 'operator' AND role <> 'operator')`); n != 0 {
		t.Fatal("an operator changed accounts")
	}
	if n := count(t, e, `SELECT count(*) FROM mimas.audit_events`); n != audits {
		t.Fatalf("forbidden operations wrote %d audit records", n-audits)
	}
}

func adminID(t *testing.T, e *env, username string) string {
	t.Helper()
	return scalarString(t, e, `SELECT id::text FROM mimas.admins WHERE username = $1`, username)
}
