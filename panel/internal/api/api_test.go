package api

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/auth"
	"github.com/1mishots/mimas/panel/internal/db"
	"github.com/1mishots/mimas/panel/internal/dbtest"
	"github.com/1mishots/mimas/panel/internal/nodes"
	"github.com/1mishots/mimas/panel/internal/pki"
	"github.com/1mishots/mimas/panel/internal/schema"
)

const password = "correct horse battery staple"

// syncBuffer collects log output from concurrent handlers.
type syncBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *syncBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *syncBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

type env struct {
	t      *testing.T
	url    string
	svc    *auth.Service
	pool   *pgxpool.Pool
	logs   *syncBuffer
	logger *slog.Logger
	nodes  *nodes.Store
	clock  *testClock
	keys   sync.Map // username -> its TOTP key, as the enrollment showed it
	host   string   // the Host of every request unless a test sets one; "" the server's address
	owner  string   // the schema owner's URL: what only restore or migrate may do
}

func testCtx(t *testing.T) context.Context {
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	t.Cleanup(cancel)
	return ctx
}

// newEnv serves the API with the test stand-in for a TOTP confirmation:
// dangerous operations pass without one. newEnvWith(t, nil) serves it as the
// program does: the auth service decides, so each needs the session's own
// confirmation.
func newEnv(t *testing.T) *env {
	t.Helper()
	return newEnvWith(t, confirmedForTests{})
}

func newEnvWith(t *testing.T, confirm confirmer) *env {
	t.Helper()
	database := dbtest.Fresh(t)
	if _, err := schema.Migrate(testCtx(t), database.OwnerURL); err != nil {
		t.Fatal(err)
	}
	pool, err := db.Open(testCtx(t), database.AppURL)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(pool.Close)
	clock := &testClock{}
	policy := auth.DefaultPolicy()
	policy.TOTPClock = clock.now
	svc, err := auth.NewService(pool, auth.Hasher{Iterations: 1000}, policy, testKeys(t, pool))
	if err != nil {
		t.Fatal(err)
	}
	logs := &syncBuffer{}
	logger := slog.New(slog.NewJSONHandler(logs, &slog.HandlerOptions{Level: slog.LevelDebug}))
	ca, err := pki.Generate(time.Now())
	if err != nil {
		t.Fatal(err)
	}
	store := nodes.New(pool, ca)
	srv := httptest.NewServer(AccessLog(logger, mustAPI(t, svc, pool, store, logger, confirm)))
	t.Cleanup(srv.Close)
	return &env{t: t, url: srv.URL, svc: svc, pool: pool, logs: logs, logger: logger, nodes: store, clock: clock, owner: database.OwnerURL}
}

type response struct {
	status int
	header http.Header
	body   map[string]any
	raw    string
}

func (e *env) do(method, path, bearer string, body any) response {
	e.t.Helper()
	headers := map[string]string{}
	if bearer != "" {
		headers["Authorization"] = "Bearer " + bearer
	}
	return e.request(method, path, body, headers)
}

// request sends a request with the given headers; "Host" sets the Host
// header (the address the request claims to come to).
func (e *env) request(method, path string, body any, headers map[string]string) response {
	e.t.Helper()
	var reader io.Reader
	switch b := body.(type) {
	case nil:
	case string:
		reader = strings.NewReader(b)
	default:
		data, _ := json.Marshal(b)
		reader = bytes.NewReader(data)
	}
	req, err := http.NewRequest(method, e.url+path, reader)
	if err != nil {
		e.t.Fatal(err)
	}
	if reader != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	if e.host != "" {
		req.Host = e.host
	}
	for name, value := range headers {
		if name == "Host" {
			req.Host = value
			continue
		}
		req.Header.Set(name, value)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		e.t.Fatal(err)
	}
	defer resp.Body.Close()
	data, _ := io.ReadAll(resp.Body)
	r := response{status: resp.StatusCode, header: resp.Header, raw: string(data)}
	_ = json.Unmarshal(data, &r.body)
	return r
}

func (e *env) expect(r response, status int, what string) response {
	e.t.Helper()
	if r.status != status {
		e.t.Fatalf("%s: status %d, want %d: %s", what, r.status, status, r.raw)
	}
	return r
}

func (e *env) setUp() {
	e.t.Helper()
	token, err := e.svc.CreateSetupToken(testCtx(e.t), time.Hour)
	if err != nil {
		e.t.Fatal(err)
	}
	e.expect(e.do("POST", "/api/v1/setup", "", map[string]string{"setup_token": token, "username": "admin", "password": password}), 201, "setup")
}

// login gives a full Bearer session of the first administrator.
func (e *env) login() string {
	e.t.Helper()
	return e.sessionFor("admin")
}

func (e *env) apiToken(session string, scopes ...string) (id, token string) {
	e.t.Helper()
	r := e.expect(e.do("POST", "/api/v1/api-tokens", session, map[string]any{"name": "billing", "scopes": scopes, "expires_in": "24h", "integration": "billing"}), 201, "create API token")
	return r.body["id"].(string), r.body["token"].(string)
}

// The whole administrator flow of step 3 through HTTP: setup, login, a
// permitted request, refusal after revocation, logout. No secret is logged.
func TestAdministratorScenarioThroughTheAPI(t *testing.T) {
	e := newEnv(t)
	setupToken, err := e.svc.CreateSetupToken(testCtx(t), time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := e.pool.Exec(testCtx(t), `INSERT INTO mimas.users (handle, display_name) VALUES ('alice', 'Alice')`); err != nil {
		t.Fatal(err)
	}
	r := e.expect(e.do("POST", "/api/v1/setup", "", map[string]string{"setup_token": setupToken, "username": "admin", "password": password}), 201, "setup")
	if r.body["username"] != "admin" {
		t.Fatalf("setup reply: %s", r.raw)
	}
	e.expect(e.do("POST", "/api/v1/setup", "", map[string]string{"setup_token": setupToken, "username": "other", "password": password}), 409, "second setup")

	r = e.expect(e.do("POST", "/api/v1/sessions", "", map[string]string{"username": "admin", "password": password}), 201, "login")
	if r.header.Get("Cache-Control") != "no-store" || r.body["stage"] != "enrollment" {
		t.Fatalf("login reply (cacheable, or not an enrollment session): %s", r.raw)
	}
	// TOTP is mandatory (ADR-0023 В3-а): the first login enables it.
	r = e.enroll("admin", r.body["token"].(string), nil)
	session := r.body["token"].(string)
	var recovery []string
	for _, c := range r.body["recovery_codes"].([]any) {
		recovery = append(recovery, c.(string))
	}
	key, _ := e.keys.Load("admin")
	r = e.expect(e.do("GET", "/api/v1/whoami", session, nil), 200, "whoami")
	if r.body["kind"] != "session" || r.body["username"] != "admin" {
		t.Fatalf("whoami: %s", r.raw)
	}

	tokenID, apiToken := e.apiToken(session, auth.ScopeUsersRead)
	r = e.expect(e.do("GET", "/api/v1/users", apiToken, nil), 200, "permitted request")
	if !strings.Contains(r.raw, `"handle":"alice"`) {
		t.Fatalf("users: %s", r.raw)
	}
	e.expect(e.do("GET", "/api/v1/api-tokens", apiToken, nil), 403, "API token lists tokens")
	r = e.expect(e.do("GET", "/api/v1/api-tokens", session, nil), 200, "list tokens")
	if strings.Contains(r.raw, apiToken) || !strings.Contains(r.raw, tokenID) {
		t.Fatalf("token list: %s", r.raw)
	}

	e.expect(e.do("DELETE", "/api/v1/api-tokens/"+tokenID, session, nil), 204, "revoke")
	e.expect(e.do("GET", "/api/v1/users", apiToken, nil), 401, "request after revocation")

	e.expect(e.do("DELETE", "/api/v1/sessions/current", session, nil), 204, "logout")
	e.expect(e.do("GET", "/api/v1/whoami", session, nil), 401, "session after logout")

	logs := e.logs.String()
	if !strings.Contains(logs, `"path":"/api/v1/users"`) {
		t.Fatalf("access log missing: %s", logs)
	}
	for _, secret := range append([]string{password, setupToken, session, apiToken, setupToken[12:], session[10:], apiToken[10:], key.(string)}, recovery...) {
		if strings.Contains(logs, secret) {
			t.Fatalf("log holds a secret:\n%s", logs)
		}
	}
}

func TestEveryInvalidCredentialGetsTheSame401(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	session := e.login()
	revokedID, revoked := e.apiToken(session, auth.ScopeUsersRead)
	e.expect(e.do("DELETE", "/api/v1/api-tokens/"+revokedID, session, nil), 204, "revoke")
	expiredID, expired := e.apiToken(session, auth.ScopeUsersRead)
	if _, err := e.pool.Exec(testCtx(t), `UPDATE mimas.api_tokens SET created_at = now() - interval '2 days', expires_at = now() - interval '1 second' WHERE id = $1`, expiredID); err != nil {
		t.Fatal(err)
	}
	var first string
	for name, bearer := range map[string]string{"missing": "", "malformed": "abc", "unknown": "mimas_api_" + strings.Repeat("A", 43),
		"revoked": revoked, "expired": expired} {
		r := e.expect(e.do("GET", "/api/v1/users", bearer, nil), 401, name)
		if r.header.Get("WWW-Authenticate") != "Bearer" {
			t.Fatalf("%s: no WWW-Authenticate", name)
		}
		// Only the correlation_id of the request may differ (ADR-0023 п.17).
		raw := strings.Replace(r.raw, r.body["correlation_id"].(string), "", 1)
		if first == "" {
			first = raw
		} else if raw != first {
			t.Fatalf("%s: 401 body differs, it tells why: %s vs %s", name, raw, first)
		}
	}
	req, _ := http.NewRequest("GET", e.url+"/api/v1/whoami", nil)
	req.Header.Add("Authorization", "Bearer "+session)
	req.Header.Add("Authorization", "Bearer "+session)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != 401 {
		t.Fatalf("two Authorization headers: %d", resp.StatusCode)
	}
}

func TestScopesAreEnforcedPerEndpoint(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	session := e.login()
	_, other := e.apiToken(session, auth.ScopeEntitlementsRead, auth.ScopeEntitlementsWrite)
	e.expect(e.do("GET", "/api/v1/users", other, nil), 403, "users without users:read")
	e.expect(e.do("GET", "/api/v1/users", session, nil), 200, "administrator session")
	e.expect(e.do("POST", "/api/v1/api-tokens", other, map[string]any{"name": "x", "scopes": []string{"users:read"}, "expires_in": "1h"}), 403, "API token creates a token")
	e.expect(e.do("DELETE", "/api/v1/sessions/current", other, nil), 403, "API token logs out")
	e.expect(e.do("POST", "/api/v1/api-tokens", session, map[string]any{"name": "x", "scopes": []string{"root"}, "expires_in": "1h"}), 400, "unknown scope")
	e.expect(e.do("POST", "/api/v1/api-tokens", session, map[string]any{"name": "x", "scopes": []string{"users:read"}, "expires_in": "9000h"}), 400, "too long lifetime")
	e.expect(e.do("POST", "/api/v1/api-tokens", session, map[string]any{"name": "x", "scopes": []string{"users:read"}}), 400, "no lifetime")
	e.expect(e.do("DELETE", "/api/v1/api-tokens/00000000-0000-0000-0000-000000000000", session, nil), 404, "unknown token")
}

// The token list names the integration of a token with rights (ADR-0018),
// so an administrator sees which bot a token belongs to; a token without
// one has null. Never the secret.
func TestTheTokenListNamesTheIntegration(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	session := e.login()
	billing, secret := e.apiToken(session, auth.ScopeEntitlementsRead)
	r := e.expect(e.do("POST", "/api/v1/api-tokens", session, map[string]any{"name": "reader", "scopes": []string{"users:read"}, "expires_in": "1h"}),
		201, "token without an integration")
	reader := r.body["id"].(string)
	r = e.expect(e.do("GET", "/api/v1/api-tokens", session, nil), 200, "list tokens")
	if strings.Contains(r.raw, secret) {
		t.Fatalf("the list shows a secret: %s", r.raw)
	}
	got := map[string]any{}
	for _, item := range r.body["api_tokens"].([]any) {
		token := item.(map[string]any)
		value, present := token["integration"]
		if !present {
			t.Fatalf("no integration field: %s", r.raw)
		}
		got[token["id"].(string)] = value
	}
	if got[billing] != "billing" || got[reader] != nil || len(got) != 2 {
		t.Fatalf("integrations: %v", got)
	}
}

func TestLoginLockoutAnswers429WithRetryAfter(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	for range auth.DefaultPolicy().MaxFailures {
		e.expect(e.do("POST", "/api/v1/sessions", "", map[string]string{"username": "admin", "password": "wrong password!!"}), 401, "wrong password")
	}
	r := e.expect(e.do("POST", "/api/v1/sessions", "", map[string]string{"username": "admin", "password": password}), 429, "locked")
	if r.header.Get("Retry-After") == "" || r.header.Get("Retry-After") == "0" {
		t.Fatalf("Retry-After: %q", r.header.Get("Retry-After"))
	}
	if strings.Contains(r.raw, password) {
		t.Fatal("reply echoes the password")
	}
}

func TestSetupEndpointErrors(t *testing.T) {
	e := newEnv(t)
	token, _ := e.svc.CreateSetupToken(testCtx(t), time.Hour)
	e.expect(e.do("POST", "/api/v1/setup", "", map[string]string{"setup_token": "mimas_setup_" + strings.Repeat("A", 43), "username": "admin", "password": password}), 401, "unknown setup token")
	r := e.expect(e.do("POST", "/api/v1/setup", "", map[string]string{"setup_token": token, "username": "admin", "password": "short"}), 400, "weak password")
	if strings.Contains(r.raw, token) {
		t.Fatal("reply echoes the setup token")
	}
	e.expect(e.do("POST", "/api/v1/setup", "", map[string]string{"setup_token": token, "username": "Bad Name", "password": password}), 400, "bad username")
	e.expect(e.do("POST", "/api/v1/setup", "", map[string]string{"setup_token": token, "username": "admin", "password": password}), 201, "setup")
}

func TestRequestBodiesAreStrictAndBounded(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	e.expect(e.do("POST", "/api/v1/sessions", "", `{"username":"admin","password":"`+password+`","extra":1}`), 400, "unknown field")
	e.expect(e.do("POST", "/api/v1/sessions", "", `{"username":"admin","password":"`+password+`"} {}`), 400, "trailing data")
	e.expect(e.do("POST", "/api/v1/sessions", "", `{"username":"admin","password":"`+strings.Repeat("a", 20000)+`"}`), 413, "huge body")
	e.expect(e.do("GET", "/api/v1/sessions", "", nil), 405, "wrong method")
	e.expect(e.do("GET", "/api/v1/nothing", "", nil), 404, "unknown path")
}

func TestAccessLogNeverRecordsHeadersQueryOrBody(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	session := e.login()
	e.do("GET", "/api/v1/whoami?token=query-secret-value", session, nil)
	e.do("POST", "/api/v1/sessions", "", map[string]string{"username": "admin", "password": "body secret value 1"})
	logs := e.logs.String()
	for _, secret := range []string{"query-secret-value", "body secret value 1", session, password} {
		if strings.Contains(logs, secret) {
			t.Fatalf("log holds %q:\n%s", secret, logs)
		}
	}
	if !strings.Contains(logs, `"status":401`) || !strings.Contains(logs, `"path":"/api/v1/whoami"`) {
		t.Fatalf("access log lacks method/path/status:\n%s", logs)
	}
}
