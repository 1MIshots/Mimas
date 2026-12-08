package api

import (
	"io"
	"log/slog"
	"net/http"
	"strconv"
	"testing"
)

// ADR-0026 п. 12 (A2 step 10в-3б): the bot's requests on `listen` are
// limited per client address before any token is looked up, and per API
// token once it is known; over a limit the answer is 429 rate_limited.

func TestTheIntegrationListenerLimitsEachAddress(t *testing.T) {
	call := addressHandler(t, Options{Class: ClassIntegration, IntegrationAddressPerMinute: 2,
		TrustedProxies: list("127.0.0.1/32")})
	for i := range 2 {
		if status, code := call("198.51.100.1:4000"); status != http.StatusNotFound {
			t.Fatalf("request %d: %d %s", i+1, status, code)
		}
	}
	if status, code := call("198.51.100.1:4000"); status != http.StatusTooManyRequests || code != "rate_limited" {
		t.Fatalf("over the limit: %d %s", status, code)
	}
	if status, _ := call("198.51.100.2:4000"); status != http.StatusNotFound {
		t.Fatalf("another address: %d", status)
	}
	// Behind the proxy each client has its own count.
	if status, _ := call("127.0.0.1:4000", "203.0.113.5"); status != http.StatusNotFound {
		t.Fatalf("a client behind the proxy: %d", status)
	}
}

func TestBotRateOptionsAreChecked(t *testing.T) {
	logger := slog.New(slog.NewTextHandler(io.Discard, nil))
	for _, opts := range []Options{
		{Class: ClassIntegration, IntegrationTokenPerMinute: -1},
		{Class: ClassIntegration, IntegrationAddressPerMinute: -1},
	} {
		if _, err := newAPI(nil, nil, nil, logger, opts, confirmedForTests{}); err == nil {
			t.Errorf("%+v accepted", opts)
		}
	}
}

// With a database: each token has its own count, a refused request says
// when to come back, and a made-up token spends nothing of a real one.
func TestTheIntegrationListenerLimitsEachToken(t *testing.T) {
	base := newEnv(t)
	serve := func(opts Options) string {
		h, err := newAPI(base.svc, base.pool, base.nodes, base.logger, opts, confirmedForTests{})
		if err != nil {
			t.Fatal(err)
		}
		return httptestServer(t, AccessLog(base.logger, h))
	}
	admin := &env{t: t, url: serve(Options{Class: ClassAdmin, WebOrigins: []string{testOrigin}}), svc: base.svc, pool: base.pool,
		logs: base.logs, logger: base.logger, nodes: base.nodes, clock: base.clock, host: testHost}
	bot := &env{t: t, url: serve(Options{Class: ClassIntegration, IntegrationTokenPerMinute: 3}), svc: base.svc, pool: base.pool,
		logs: base.logs, logger: base.logger, nodes: base.nodes, clock: base.clock}
	admin.setUp()
	session := admin.login()
	_, first := admin.apiToken(session, "users:read")
	_, second := admin.apiToken(session, "users:read")
	for range 5 {
		bot.expect(bot.do("GET", "/api/v1/whoami", "made-up-token", nil), http.StatusUnauthorized, "a made-up token")
	}
	for i := range 3 {
		bot.expect(bot.do("GET", "/api/v1/whoami", first, nil), http.StatusOK, "request "+strconv.Itoa(i+1))
	}
	r := bot.expect(bot.do("GET", "/api/v1/whoami", first, nil), http.StatusTooManyRequests, "over the limit")
	if r.body["error"] != "rate_limited" {
		t.Fatalf("over the limit: %s", r.raw)
	}
	bot.expect(bot.do("GET", "/api/v1/whoami", second, nil), http.StatusOK, "another token")
	// The administrator's listener has no token limit to share.
	admin.expect(admin.do("GET", "/api/v1/whoami", session, nil), http.StatusOK, "the administrator")
}

// Issue #82: a request refused by the token limit records nothing; only an
// accepted request moves the token's last use.
func TestARefusedTokenRequestLeavesLastUseAlone(t *testing.T) {
	base := newEnv(t)
	h, err := newAPI(base.svc, base.pool, base.nodes, base.logger, Options{Class: ClassAdmin, WebOrigins: []string{testOrigin}}, confirmedForTests{})
	if err != nil {
		t.Fatal(err)
	}
	admin := &env{t: t, url: httptestServer(t, AccessLog(base.logger, h)), svc: base.svc, pool: base.pool,
		logs: base.logs, logger: base.logger, nodes: base.nodes, clock: base.clock, host: testHost}
	h, err = newAPI(base.svc, base.pool, base.nodes, base.logger, Options{Class: ClassIntegration, IntegrationTokenPerMinute: 1}, confirmedForTests{})
	if err != nil {
		t.Fatal(err)
	}
	bot := &env{t: t, url: httptestServer(t, AccessLog(base.logger, h)), svc: base.svc, pool: base.pool,
		logs: base.logs, logger: base.logger, nodes: base.nodes, clock: base.clock}
	admin.setUp()
	id, token := admin.apiToken(admin.login(), "users:read")
	lastUse := func() string {
		var at *string
		if err := base.pool.QueryRow(testCtx(t), `SELECT last_used_at::text FROM mimas.api_tokens WHERE id = $1`, id).Scan(&at); err != nil {
			t.Fatal(err)
		}
		if at == nil {
			return "never"
		}
		return *at
	}
	if got := lastUse(); got != "never" {
		t.Fatalf("a new token: %s", got)
	}
	bot.expect(bot.do("GET", "/api/v1/whoami", token, nil), http.StatusOK, "an accepted request")
	if lastUse() == "never" {
		t.Fatal("an accepted request did not record its use")
	}
	const marker = "2000-01-01T00:00:00Z"
	if _, err := base.pool.Exec(testCtx(t), `UPDATE mimas.api_tokens SET last_used_at = $2::timestamptz WHERE id = $1`, id, marker); err != nil {
		t.Fatal(err)
	}
	for range 3 {
		bot.expect(bot.do("GET", "/api/v1/whoami", token, nil), http.StatusTooManyRequests, "over the limit")
	}
	var kept bool
	if err := base.pool.QueryRow(testCtx(t), `SELECT last_used_at = $2::timestamptz FROM mimas.api_tokens WHERE id = $1`, id, marker).Scan(&kept); err != nil {
		t.Fatal(err)
	}
	if !kept {
		t.Fatalf("a refused request moved the last use to %s", lastUse())
	}
}
