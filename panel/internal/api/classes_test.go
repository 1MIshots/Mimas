package api

import (
	"io"
	"log/slog"
	"testing"
)

// ADR-0026 п. 1–3 (A2 step 10б): every route has exactly one class, admin or
// integration; the admin listener serves only admin routes to administrator
// sessions, the integration listener only integration routes to API tokens.
// The expectation is written here independently of routes.go.

// integrationRoutes are the routes of the bot's panel (ADR-0018) and the
// token reads kept from A1; every other route is an admin route.
var integrationRoutes = map[string]bool{
	"PUT /api/v1/entitlements/{external_id}":       true,
	"GET /api/v1/entitlements/{external_id}":       true,
	"GET /api/v1/entitlements":                     true,
	"GET /api/v1/entitlements/{external_id}/usage": true,
	"GET /api/v1/reconciliation":                   true,
	"POST /api/v1/reconciliation/confirm":          true,
	"POST /api/v1/reconciliation/complete":         true,
	"GET /api/v1/whoami":                           true,
	"GET /api/v1/users":                            true,
}

// adminToo: integration routes that administrators also have on their own
// listener, with their roles.
var adminToo = map[string]bool{"GET /api/v1/whoami": true, "GET /api/v1/users": true}

func TestEveryRouteHasExactlyOneClass(t *testing.T) {
	h := &handler{}
	type key struct {
		pattern string
		class   Class
	}
	seen := map[key]bool{}
	for _, rt := range h.routes() {
		switch rt.class {
		case ClassAdmin:
			if integrationRoutes[rt.pattern] && !adminToo[rt.pattern] {
				t.Errorf("%s is an admin route, want integration only", rt.pattern)
			}
			if rt.tokens != "" {
				t.Errorf("admin route %s accepts API tokens", rt.pattern)
			}
		case ClassIntegration:
			if !integrationRoutes[rt.pattern] {
				t.Errorf("%s is an integration route, want admin", rt.pattern)
			}
			if rt.public || len(rt.roles) != 0 || rt.stages != nil || rt.tokens == "" {
				t.Errorf("integration route %s must accept API tokens only: %+v", rt.pattern, rt.access)
			}
		default:
			t.Errorf("route %s has no class (%d)", rt.pattern, rt.class)
		}
		k := key{rt.pattern, rt.class}
		if seen[k] {
			t.Errorf("route %s of class %d is registered twice", rt.pattern, rt.class)
		}
		seen[k] = true
	}
	for pattern := range wantMatrix {
		admin, integration := seen[key{pattern, ClassAdmin}], seen[key{pattern, ClassIntegration}]
		if integration != integrationRoutes[pattern] || admin != (!integrationRoutes[pattern] || adminToo[pattern]) {
			t.Errorf("%s: admin %v integration %v", pattern, admin, integration)
		}
	}
}

// Each listener's table holds only its class; the table of the single A1
// listener holds every route once (TestTheRouteTableMatchesTheExpectedMatrix).
func TestEachListenerTableHasOnlyItsClass(t *testing.T) {
	h := &handler{}
	for _, class := range []Class{ClassAdmin, ClassIntegration} {
		n := 0
		for _, rt := range h.table(class) {
			if rt.class != class {
				t.Errorf("table %d has %s of class %d", class, rt.pattern, rt.class)
			}
			n++
		}
		if n == 0 {
			t.Errorf("table %d is empty", class)
		}
	}
	patterns := map[string]bool{}
	for _, rt := range h.table(ClassAll) {
		if patterns[rt.pattern] {
			t.Errorf("the single listener has %s twice", rt.pattern)
		}
		patterns[rt.pattern] = true
	}
}

func TestListenerOptionsAreChecked(t *testing.T) {
	logger := slog.New(slog.NewTextHandler(io.Discard, nil))
	for name, opts := range map[string]Options{
		"admin without its origin":      {Class: ClassAdmin},
		"integration with web sessions": {Class: ClassIntegration, WebOrigins: []string{testOrigin}},
		"unknown class":                 {Class: Class(9), WebOrigins: []string{testOrigin}},
		"admin with a bad origin":       {Class: ClassAdmin, WebOrigins: []string{"http://admin.mimas.test"}},
	} {
		if _, err := newAPI(nil, nil, nil, logger, opts, confirmedForTests{}); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
	for name, opts := range map[string]Options{
		"admin":       {Class: ClassAdmin, WebOrigins: []string{testOrigin}},
		"integration": {Class: ClassIntegration},
		"single":      {},
	} {
		if _, err := newAPI(nil, nil, nil, logger, opts, confirmedForTests{}); err != nil {
			t.Errorf("%s: %v", name, err)
		}
	}
}

// newSplitEnv serves the API as two listeners over one database, as serve
// does with an `admin` block: admin requests come to testHost.
func newSplitEnv(t *testing.T) (admin, integration *env) {
	t.Helper()
	base := newEnv(t)
	serve := func(opts Options) string {
		h, err := newAPI(base.svc, base.pool, base.nodes, base.logger, opts, confirmedForTests{})
		if err != nil {
			t.Fatal(err)
		}
		return httptestServer(t, AccessLog(base.logger, h))
	}
	admin = &env{t: t, url: serve(Options{Class: ClassAdmin, WebOrigins: []string{testOrigin}}), svc: base.svc, pool: base.pool,
		logs: base.logs, logger: base.logger, nodes: base.nodes, clock: base.clock, host: testHost}
	integration = &env{t: t, url: serve(Options{Class: ClassIntegration}), svc: base.svc, pool: base.pool,
		logs: base.logs, logger: base.logger, nodes: base.nodes, clock: base.clock}
	return admin, integration
}

func TestEachListenerServesOnlyItsRoutesAndCredentials(t *testing.T) {
	admin, integration := newSplitEnv(t)
	admin.setUp()
	session := admin.login()
	_, token := admin.apiToken(session, "entitlements:read", "users:read")

	// Administrators' routes do not exist on the integration listener.
	for _, path := range []string{"/api/v1/setup", "/api/v1/recovery", "/api/v1/sessions"} {
		r := integration.expect(integration.do("POST", path, "", map[string]string{"username": "admin", "password": password}), 404, path)
		if r.body["error"] != "not_found" {
			t.Fatalf("%s: %s", path, r.raw)
		}
	}
	integration.expect(integration.do("GET", "/api/v1/admins", token, nil), 404, "admins on integration")
	// Integration routes do not exist on the admin listener.
	admin.expect(admin.do("GET", "/api/v1/entitlements", session, nil), 404, "entitlements on admin")

	// The integration listener takes API tokens only: a session is 401 (ADR-0026 scenario 6).
	integration.expect(integration.do("GET", "/api/v1/entitlements", token, nil), 200, "entitlements with a token")
	integration.expect(integration.do("GET", "/api/v1/users", token, nil), 200, "users with a token")
	integration.expect(integration.do("GET", "/api/v1/whoami", token, nil), 200, "whoami with a token")
	for _, path := range []string{"/api/v1/whoami", "/api/v1/users", "/api/v1/entitlements"} {
		r := integration.expect(integration.do("GET", path, session, nil), 401, path+" with a session")
		if r.body["error"] != "unauthenticated" {
			t.Fatalf("%s with a session: %s", path, r.raw)
		}
	}
	// The admin listener takes administrator sessions only.
	admin.expect(admin.do("GET", "/api/v1/whoami", session, nil), 200, "whoami with a session")
	admin.expect(admin.do("GET", "/api/v1/users", session, nil), 200, "users with a session")
	for _, path := range []string{"/api/v1/whoami", "/api/v1/users", "/api/v1/nodes"} {
		r := admin.expect(admin.do("GET", path, token, nil), 401, path+" with a token")
		if r.body["error"] != "unauthenticated" {
			t.Fatalf("%s with a token: %s", path, r.raw)
		}
	}
}

// ADR-0026 scenario 5: a request to the admin listener under another Host is
// refused before anything else, a login too: it never reaches the password
// check or the lockout counter.
func TestTheAdminListenerRefusesAnotherHostBeforeTheSession(t *testing.T) {
	admin, _ := newSplitEnv(t)
	admin.setUp()
	session := admin.login()
	for _, host := range []string{"127.0.0.1:8443", "localhost:8443", "admin.mimas.test", "admin.mimas.test:9443", "evil.test:8443"} {
		for _, rq := range []struct {
			method, path string
			body         any
		}{
			{"GET", "/api/v1/whoami", nil},
			{"GET", "/api/v1/no-such-route", nil},
			{"POST", "/api/v1/sessions", map[string]string{"username": "admin", "password": "wrong password"}},
			{"POST", "/api/v1/sessions", map[string]string{"username": "admin", "password": "wrong password"}},
		} {
			r := admin.request(rq.method, rq.path, rq.body, map[string]string{"Host": host, "Authorization": "Bearer " + session})
			if r.status != 403 || r.body["error"] != "host_not_allowed" {
				t.Fatalf("%s %s with Host %s: %d %s", rq.method, rq.path, host, r.status, r.raw)
			}
			if r.header.Get("X-Correlation-ID") == "" || r.header.Get("Strict-Transport-Security") == "" {
				t.Fatalf("refusal without the API headers: %v", r.header)
			}
		}
	}
	// Ten wrong passwords under another Host (the lockout is after five) did
	// not lock the account.
	admin.expect(admin.do("POST", "/api/v1/sessions", "", map[string]string{"username": "admin", "password": password}), 201,
		"login after refusals under another Host")
}
