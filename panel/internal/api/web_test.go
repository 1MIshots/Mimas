package api

import (
	"strings"
	"testing"
)

// ADR-0023 п.13–15 and scenarios 3, 5, 6: browser sessions in the __Host-
// cookie, CSRF protection of every changing request with the cookie (an
// Authorization header never exempts it), Origin and Host checks.

type browser struct {
	cookie, csrf, stage string
}

// webLogin logs username in through the browser with its password and
// TOTP (enabling it when the account has none) and returns the full
// cookie session.
func (e *env) webLogin(username string) browser {
	e.t.Helper()
	b := e.webPassword(username)
	var r response
	switch b.stage {
	case "second_factor":
		r = e.expect(e.request("POST", "/api/v1/sessions/current/second-factor", map[string]string{"code": e.code(username)}, b.headers(nil)),
			201, "web second factor")
	case "enrollment":
		r = e.enroll(username, "", b.headers(nil))
	default:
		e.t.Fatalf("web login stage %q", b.stage)
	}
	return e.cookieOf(r)
}

// webPassword is the password step of a browser login: a restricted session.
func (e *env) webPassword(username string) browser {
	e.t.Helper()
	r := e.expect(e.request("POST", "/api/v1/sessions", map[string]any{"username": username, "password": password, "web": true},
		map[string]string{"Host": testHost, "Origin": testOrigin}), 201, "web login")
	return e.cookieOf(r)
}

// cookieOf reads the one session cookie and the CSRF token of a reply.
func (e *env) cookieOf(r response) browser {
	e.t.Helper()
	cookies := r.header.Values("Set-Cookie")
	if len(cookies) != 1 {
		e.t.Fatalf("Set-Cookie: %q", cookies)
	}
	value, _, _ := strings.Cut(strings.TrimPrefix(cookies[0], sessionCookieName+"="), ";")
	csrf, _ := r.body["csrf_token"].(string)
	stage, _ := r.body["stage"].(string)
	return browser{cookie: value, csrf: csrf, stage: stage}
}

// headers of a request the admin page makes; change() edits them.
func (b browser) headers(change func(map[string]string)) map[string]string {
	h := map[string]string{"Host": testHost, "Origin": testOrigin, "Cookie": sessionCookieName + "=" + b.cookie, csrfHeader: b.csrf}
	if change != nil {
		change(h)
	}
	return h
}

func TestTheSessionCookieHasExactlyTheSafeAttributes(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	r := e.expect(e.request("POST", "/api/v1/sessions", map[string]any{"username": "admin", "password": password, "web": true},
		map[string]string{"Host": testHost, "Origin": testOrigin}), 201, "web login")
	cookie := r.header.Get("Set-Cookie")
	name, attributes, _ := strings.Cut(cookie, ";")
	got := map[string]bool{}
	for _, a := range strings.Split(attributes, ";") {
		got[strings.TrimSpace(a)] = true
	}
	want := map[string]bool{"Path=/": true, "HttpOnly": true, "Secure": true, "SameSite=Strict": true}
	if !strings.HasPrefix(name, sessionCookieName+"=mimas_ses_") || len(got) != len(want) {
		t.Fatalf("Set-Cookie: %s", cookie)
	}
	for a := range want {
		if !got[a] {
			t.Fatalf("Set-Cookie without %s: %s", a, cookie)
		}
	}
	if _, ok := r.body["token"]; ok || strings.Contains(r.raw, strings.TrimPrefix(name, sessionCookieName+"=")) {
		t.Fatalf("the session token is in the reply body: %s", r.raw)
	}
	// The CSRF token is a separate random value, not the session token.
	csrf, _ := r.body["csrf_token"].(string)
	if !strings.HasPrefix(csrf, "mimas_csrf_") || strings.Contains(cookie, strings.TrimPrefix(csrf, "mimas_csrf_")) {
		t.Fatalf("csrf token %q, cookie %s", csrf, cookie)
	}
	var stored []byte
	if err := e.pool.QueryRow(testCtx(t), `SELECT csrf_hash FROM mimas.admin_sessions WHERE transport = 'cookie'`).Scan(&stored); err != nil ||
		len(stored) != 32 || strings.Contains(string(stored), csrf) {
		t.Fatalf("stored CSRF: %x %v", stored, err)
	}
	if h := r.header; h.Get("Cache-Control") != "no-store" || !strings.Contains(h.Get("Content-Security-Policy"), "frame-ancestors 'none'") ||
		h.Get("X-Content-Type-Options") != "nosniff" || h.Get("Strict-Transport-Security") == "" {
		t.Fatalf("security headers: %v", h)
	}
}

func TestABrowserLoginMustComeFromTheAdminPage(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	body := map[string]any{"username": "admin", "password": password, "web": true}
	for name, headers := range map[string]map[string]string{
		"foreign origin":   {"Host": testHost, "Origin": "http://localhost:3000"},
		"another host":     {"Host": "evil.example:8443", "Origin": "https://evil.example:8443"},
		"no origin at all": {"Host": testHost},
	} {
		r := e.request("POST", "/api/v1/sessions", body, headers)
		if r.status != 403 || r.header.Get("Set-Cookie") != "" {
			t.Errorf("%s: %d %s", name, r.status, r.raw)
		}
	}
	if n := count(t, e, `SELECT count(*) FROM mimas.admin_sessions`); n != 0 {
		t.Fatalf("%d sessions issued", n)
	}
}

// Scenario 5: a changing request with the cookie and a wrong or missing CSRF
// token or Origin is refused and changes nothing; the right one passes.
func TestEveryChangingCookieRequestPassesBothCSRFChecks(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	b := e.webLogin("admin")
	other := e.webLogin("admin")
	create := func(headers map[string]string, name string) response {
		return e.request("POST", "/api/v1/nodes", map[string]string{"name": name}, headers)
	}
	cases := map[string]func(map[string]string){
		"no CSRF header":            func(h map[string]string) { delete(h, csrfHeader) },
		"empty CSRF header":         func(h map[string]string) { h[csrfHeader] = "" },
		"another session's token":   func(h map[string]string) { h[csrfHeader] = other.csrf },
		"the session token as CSRF": func(h map[string]string) { h[csrfHeader] = b.cookie },
		"origin of localhost":       func(h map[string]string) { h["Origin"] = "http://localhost:3000" },
		"origin of another port":    func(h map[string]string) { h["Origin"] = "https://admin.mimas.test" },
		"origin of another domain":  func(h map[string]string) { h["Origin"] = "https://evil.example" },
		"no origin, cross-site":     func(h map[string]string) { delete(h, "Origin"); h["Sec-Fetch-Site"] = "cross-site" },
		"no origin, no fetch site":  func(h map[string]string) { delete(h, "Origin") },
	}
	for name, change := range cases {
		r := create(b.headers(change), "eu-1")
		if r.status != 403 || r.body["error"] != "csrf_failed" {
			t.Errorf("%s: %d %s", name, r.status, r.raw)
		}
	}
	if n := count(t, e, `SELECT count(*) FROM mimas.nodes`); n != 0 {
		t.Fatalf("refused requests created %d nodes", n)
	}
	e.expect(create(b.headers(nil), "eu-1"), 201, "the admin page creates a node")
	e.expect(create(b.headers(func(h map[string]string) { delete(h, "Origin"); h["Sec-Fetch-Site"] = "same-origin" }), "eu-2"), 201,
		"same-origin fetch without Origin")
	// Reading needs no CSRF token.
	e.expect(e.request("GET", "/api/v1/nodes", nil, b.headers(func(h map[string]string) { delete(h, csrfHeader); delete(h, "Origin") })), 200, "read")
}

// The owner's rule (В14): an Authorization header never exempts a cookie
// request from the CSRF checks; with both credentials the request is refused.
func TestAnAuthorizationHeaderDoesNotBypassCSRF(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	b := e.webLogin("admin")
	bearer := e.login()
	for name, change := range map[string]func(map[string]string){
		"no CSRF token": func(h map[string]string) { delete(h, csrfHeader); h["Authorization"] = "Bearer " + bearer },
		"foreign origin": func(h map[string]string) {
			h["Origin"] = "http://localhost:3000"
			h["Authorization"] = "Bearer " + bearer
		},
		"right CSRF token": func(h map[string]string) { h["Authorization"] = "Bearer " + bearer },
	} {
		r := e.request("POST", "/api/v1/nodes", map[string]string{"name": "eu-1"}, b.headers(change))
		if r.status != 403 && r.status != 400 {
			t.Errorf("%s: %d %s", name, r.status, r.raw)
		}
	}
	r := e.request("POST", "/api/v1/nodes", map[string]string{"name": "eu-1"}, b.headers(func(h map[string]string) {
		delete(h, csrfHeader)
		h["Authorization"] = "Bearer " + bearer
	}))
	if r.body["error"] != "csrf_failed" {
		t.Fatalf("cookie + Authorization without CSRF: %s", r.raw)
	}
	if n := count(t, e, `SELECT count(*) FROM mimas.nodes`); n != 0 {
		t.Fatalf("%d nodes", n)
	}
	// A Bearer request without any cookie needs no CSRF token.
	e.expect(e.do("POST", "/api/v1/nodes", bearer, map[string]string{"name": "eu-1"}), 201, "Bearer request")
}

// Each session is accepted only the way it was issued.
func TestASessionIsAcceptedOnlyTheWayItWasIssued(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	b := e.webLogin("admin")
	bearer := e.login()
	e.expect(e.do("GET", "/api/v1/whoami", b.cookie, nil), 401, "cookie session as Bearer")
	r := e.request("GET", "/api/v1/whoami", nil, map[string]string{"Host": testHost, "Cookie": sessionCookieName + "=" + bearer})
	e.expect(r, 401, "Bearer session as cookie")
	r = e.request("GET", "/api/v1/whoami", nil, map[string]string{"Host": testHost,
		"Cookie": sessionCookieName + "=" + b.cookie + "; " + sessionCookieName + "=" + b.cookie})
	if r.status != 400 {
		t.Fatalf("two session cookies: %d %s", r.status, r.raw)
	}
}

// Scenario 6: a request with the cookie to another Host (DNS rebinding) is
// refused before the session is looked at.
func TestACookieRequestToAnotherHostIsRefused(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	b := e.webLogin("admin")
	for _, host := range []string{"evil.example:8443", "127.0.0.1:8443", "admin.mimas.test", "localhost:8443"} {
		r := e.request("GET", "/api/v1/whoami", nil, b.headers(func(h map[string]string) { h["Host"] = host }))
		if r.status != 403 || r.body["error"] != "host_not_allowed" {
			t.Errorf("Host %s: %d %s", host, r.status, r.raw)
		}
	}
	e.expect(e.request("GET", "/api/v1/whoami", nil, b.headers(nil)), 200, "admin host")
}

func TestLogoutEndsTheCookieSession(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	b := e.webLogin("admin")
	r := e.expect(e.request("DELETE", "/api/v1/sessions/current", nil, b.headers(nil)), 204, "logout")
	if c := r.header.Get("Set-Cookie"); !strings.HasPrefix(c, sessionCookieName+"=;") || !strings.Contains(c, "Max-Age=0") {
		t.Fatalf("logout cookie: %s", c)
	}
	e.expect(e.request("GET", "/api/v1/whoami", nil, b.headers(nil)), 401, "after logout")
}

func TestWithoutWebOriginsThereAreNoBrowserSessions(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	b := e.webLogin("admin")
	h, err := newAPI(e.svc, e.pool, nil, e.logger, Options{}, confirmedForTests{})
	if err != nil {
		t.Fatal(err)
	}
	srv := httptestServer(t, h)
	e.url = srv
	r := e.request("POST", "/api/v1/sessions", map[string]any{"username": "admin", "password": password, "web": true},
		map[string]string{"Host": testHost, "Origin": testOrigin})
	if r.status != 403 || r.body["error"] != "web_sessions_disabled" {
		t.Fatalf("web login without origins: %d %s", r.status, r.raw)
	}
	r = e.request("GET", "/api/v1/whoami", nil, b.headers(nil))
	if r.status != 403 || r.body["error"] != "web_sessions_disabled" {
		t.Fatalf("cookie without origins: %d %s", r.status, r.raw)
	}
}

func TestWebOriginsAreExactHTTPSOrigins(t *testing.T) {
	for _, bad := range []string{"http://admin.example", "https://admin.example/", "https://Admin.example", "https://admin.example:443",
		"https://admin.example/path", "https://user@admin.example", "admin.example", "https://"} {
		if err := ValidateWebOrigins([]string{bad}); err == nil {
			t.Errorf("accepted %q", bad)
		}
	}
	if err := ValidateWebOrigins([]string{"https://admin.example", "https://admin.example:8443"}); err != nil {
		t.Fatal(err)
	}
}
