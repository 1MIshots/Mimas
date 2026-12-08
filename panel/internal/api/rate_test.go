package api

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"
)

// ADR-0026 п. 12 (A2 step 10в-3): setup, login and the TOTP code steps are
// limited per client address before any check of a password, a token or a
// session; over the limit the answer is 429 rate_limited with Retry-After.

// attemptRoutes are the routes that check a secret a guesser could try.
var attemptRoutes = []string{
	"POST /api/v1/setup",
	"POST /api/v1/recovery",
	"POST /api/v1/sessions",
	"POST /api/v1/sessions/current/second-factor",
	"POST /api/v1/sessions/current/confirmation",
}

type rateCall func(method, path, peer string, forwarded ...string) (status int, code, retry string)

func rateHandler(t *testing.T, opts Options, logs io.Writer) rateCall {
	t.Helper()
	if logs == nil {
		logs = io.Discard
	}
	h, err := newAPI(nil, nil, nil, slog.New(slog.NewTextHandler(logs, nil)), opts, confirmedForTests{})
	if err != nil {
		t.Fatal(err)
	}
	return func(method, path, peer string, forwarded ...string) (int, string, string) {
		// "{" is not JSON: a request that gets through answers bad_request
		// (or unauthenticated on a session route) without touching a store.
		r := httptest.NewRequest(method, path, strings.NewReader("{"))
		r.RemoteAddr = peer
		if opts.Class == ClassAdmin {
			r.Host = testHost
		}
		for _, v := range forwarded {
			r.Header.Add("X-Forwarded-For", v)
		}
		w := httptest.NewRecorder()
		h.ServeHTTP(w, r)
		var body map[string]any
		_ = json.Unmarshal(w.Body.Bytes(), &body)
		code, _ := body["error"].(string)
		return w.Code, code, w.Header().Get("Retry-After")
	}
}

func adminRates(perMinute int) Options {
	return Options{Class: ClassAdmin, WebOrigins: []string{testOrigin}, LoginPerMinute: perMinute, Listener: "admin"}
}

func TestEveryAttemptRouteIsLimitedBeforeItsChecks(t *testing.T) {
	for _, pattern := range attemptRoutes {
		method, path, _ := strings.Cut(pattern, " ")
		call := rateHandler(t, adminRates(2), nil)
		for i := range 2 {
			if status, code, _ := call(method, path, "198.51.100.1:4000"); status == http.StatusTooManyRequests {
				t.Fatalf("%s: attempt %d refused (%s)", pattern, i+1, code)
			}
		}
		status, code, retry := call(method, path, "198.51.100.1:4000")
		if status != http.StatusTooManyRequests || code != "rate_limited" {
			t.Fatalf("%s: third attempt %d %s, want 429 rate_limited", pattern, status, code)
		}
		// 2 a minute: the next one in 30 s.
		if seconds, err := strconv.Atoi(retry); err != nil || seconds < 1 || seconds > 30 {
			t.Fatalf("%s: Retry-After %q", pattern, retry)
		}
		// Another address has its own count.
		if status, _, _ := call(method, path, "198.51.100.2:4000"); status == http.StatusTooManyRequests {
			t.Fatalf("%s: another address was refused", pattern)
		}
	}
}

func TestOtherRoutesAreNotLimitedAsAttempts(t *testing.T) {
	call := rateHandler(t, adminRates(1), nil)
	for range 5 {
		if status, code, _ := call("GET", "/api/v1/whoami", "198.51.100.1:4000"); status != http.StatusUnauthorized {
			t.Fatalf("whoami: %d %s, want 401", status, code)
		}
	}
	// And they do not spend the address's attempts.
	if status, _, _ := call("POST", "/api/v1/sessions", "198.51.100.1:4000"); status == http.StatusTooManyRequests {
		t.Fatal("whoami spent the login attempts")
	}
}

// On the single A1 listener behind Nginx the client address comes from the
// proxy's header: two clients behind one proxy are counted apart.
func TestAttemptsBehindAProxyAreCountedPerClient(t *testing.T) {
	call := rateHandler(t, Options{LoginPerMinute: 1, TrustedProxies: list("127.0.0.1/32")}, nil)
	if status, _, _ := call("POST", "/api/v1/sessions", "127.0.0.1:4000", "203.0.113.5"); status == http.StatusTooManyRequests {
		t.Fatal("first client refused")
	}
	if status, _, _ := call("POST", "/api/v1/sessions", "127.0.0.1:4000", "203.0.113.5"); status != http.StatusTooManyRequests {
		t.Fatal("first client not limited")
	}
	if status, _, _ := call("POST", "/api/v1/sessions", "127.0.0.1:4000", "203.0.113.6"); status == http.StatusTooManyRequests {
		t.Fatal("a second client behind the same proxy was refused")
	}
}

func TestRefusedAttemptsAreLoggedThinly(t *testing.T) {
	var logs bytes.Buffer
	call := rateHandler(t, adminRates(1), &logs)
	for range 6 {
		call("POST", "/api/v1/sessions", "198.51.100.1:4000")
	}
	out := logs.String()
	if n := strings.Count(out, "requests refused over the rate limit"); n != 1 {
		t.Fatalf("%d records for 5 refusals, want 1:\n%s", n, out)
	}
	if !strings.Contains(out, "listener=admin") || !strings.Contains(out, "login=1") {
		t.Fatalf("no listener or limit in the record:\n%s", out)
	}
}

func TestLoginRateOptionIsChecked(t *testing.T) {
	logger := slog.New(slog.NewTextHandler(io.Discard, nil))
	if _, err := newAPI(nil, nil, nil, logger, Options{LoginPerMinute: -1}, confirmedForTests{}); err == nil {
		t.Fatal("a negative login rate was accepted")
	}
}

// With a database: a refused attempt never reaches the password check, so
// the lockout counter of the name (ADR-0017) does not grow.
func TestARefusedLoginDoesNotCountAgainstTheName(t *testing.T) {
	base := newEnv(t)
	h, err := newAPI(base.svc, base.pool, base.nodes, base.logger, adminRates(3), confirmedForTests{})
	if err != nil {
		t.Fatal(err)
	}
	admin := &env{t: t, url: httptestServer(t, AccessLog(base.logger, h)), svc: base.svc, pool: base.pool,
		logs: base.logs, logger: base.logger, nodes: base.nodes, clock: base.clock, host: testHost}
	admin.setUp() // the first attempt
	for range 2 {
		admin.expect(admin.do("POST", "/api/v1/sessions", "", map[string]string{"username": "admin", "password": "wrong password"}),
			http.StatusUnauthorized, "a wrong password")
	}
	failures := func() int {
		t.Helper()
		var n int
		if err := admin.pool.QueryRow(context.Background(), `SELECT coalesce(sum(failures), 0) FROM mimas.login_throttle`).Scan(&n); err != nil {
			t.Fatal(err)
		}
		return n
	}
	if n := failures(); n != 2 {
		t.Fatalf("%d failures counted, want 2", n)
	}
	for _, pw := range []string{"wrong password", password} {
		r := admin.expect(admin.do("POST", "/api/v1/sessions", "", map[string]string{"username": "admin", "password": pw}),
			http.StatusTooManyRequests, "over the limit")
		if r.body["error"] != "rate_limited" {
			t.Fatalf("over the limit: %s", r.raw)
		}
	}
	if n := failures(); n != 2 {
		t.Fatalf("refused attempts reached the password check: %d failures", n)
	}
}
