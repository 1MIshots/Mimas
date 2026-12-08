package auth

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"

	panelcrypto "github.com/1mishots/mimas/panel/internal/crypto"
	"github.com/1mishots/mimas/panel/internal/db"
	"github.com/1mishots/mimas/panel/internal/dbtest"
	"github.com/1mishots/mimas/panel/internal/schema"
)

// MIM-SEC-001 (part), ADR-0017.

const password = "correct horse battery staple"

func testCtx(t *testing.T) context.Context {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	t.Cleanup(cancel)
	return ctx
}

func migratedPool(t *testing.T) *pgxpool.Pool {
	t.Helper()
	app, _ := migratedPools(t)
	return app
}

// migratedPools gives the application's pool and the owner's (tests use
// the owner to set up states the application may not create).
func migratedPools(t *testing.T) (app, owner *pgxpool.Pool) {
	t.Helper()
	database := dbtest.Fresh(t)
	if _, err := schema.Migrate(testCtx(t), database.OwnerURL); err != nil {
		t.Fatal(err)
	}
	app, err := db.Open(testCtx(t), database.AppURL)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(app.Close)
	owner, err = db.Open(testCtx(t), database.OwnerURL)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(owner.Close)
	return app, owner
}

var (
	kekOnce sync.Once
	testKEK panelcrypto.Key
	kekErr  error
)

// testRing opens the key ring of a test database; one KEK serves the whole
// test binary, so a database is opened again with the same one.
func testRing(t *testing.T, pool *pgxpool.Pool) *panelcrypto.Ring {
	t.Helper()
	kekOnce.Do(func() {
		dir, err := os.MkdirTemp("", "mimas-auth-kek-")
		if err != nil {
			kekErr = err
			return
		}
		defer os.RemoveAll(dir)
		file := filepath.Join(dir, "kek")
		if kekErr = panelcrypto.InitKeyFile(file); kekErr != nil {
			return
		}
		testKEK, kekErr = panelcrypto.LoadKeyFile(file)
	})
	if kekErr != nil {
		t.Fatal(kekErr)
	}
	ring, err := panelcrypto.Open(testCtx(t), pool, testKEK)
	if err != nil {
		t.Fatal(err)
	}
	return ring
}

func newTestService(t *testing.T, pool *pgxpool.Pool, policy Policy) *Service {
	t.Helper()
	if policy.TOTPClock == nil {
		policy.TOTPClock = totpClock.now
	}
	s, err := NewService(pool, fast, policy, testRing(t, pool))
	if err != nil {
		t.Fatal(err)
	}
	return s
}

func fixture(t *testing.T) (*Service, *pgxpool.Pool) {
	pool := migratedPool(t)
	return newTestService(t, pool, DefaultPolicy()), pool
}

func setUp(t *testing.T, s *Service) {
	t.Helper()
	token, err := s.CreateSetupToken(testCtx(t), time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := s.CompleteSetup(testCtx(t), token, "admin", password); err != nil {
		t.Fatal(err)
	}
}

func login(t *testing.T, s *Service) (string, Principal) {
	t.Helper()
	session, err := s.Login(testCtx(t), "admin", password)
	if err != nil {
		t.Fatal(err)
	}
	p, err := s.Authenticate(testCtx(t), session.Token)
	if err != nil {
		t.Fatal(err)
	}
	return session.Token, p
}

func count(t *testing.T, pool *pgxpool.Pool, query string, args ...any) int {
	t.Helper()
	var n int
	if err := pool.QueryRow(testCtx(t), query, args...).Scan(&n); err != nil {
		t.Fatal(err)
	}
	return n
}

func exec(t *testing.T, pool *pgxpool.Pool, query string, args ...any) {
	t.Helper()
	if _, err := pool.Exec(testCtx(t), query, args...); err != nil {
		t.Fatal(err)
	}
}

func TestSetupCreatesTheFirstAdministratorOnlyOnce(t *testing.T) {
	s, pool := fixture(t)
	token, err := s.CreateSetupToken(testCtx(t), time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.HasPrefix(token, string(KindSetup)) {
		t.Fatalf("setup token shape: %q", token)
	}
	admin, err := s.CompleteSetup(testCtx(t), token, "admin", password)
	if err != nil || admin.Username != "admin" || admin.ID == "" {
		t.Fatalf("setup: %+v %v", admin, err)
	}
	if _, err := s.CompleteSetup(testCtx(t), token, "second", password); err == nil {
		t.Fatal("setup token reused")
	}
	if _, err := s.CreateSetupToken(testCtx(t), time.Hour); !errors.Is(err, ErrAlreadySetUp) {
		t.Fatalf("new setup token after setup: %v", err)
	}
	if n := count(t, pool, `SELECT count(*) FROM mimas.admins`); n != 1 {
		t.Fatalf("%d administrators", n)
	}
}

// parallelSetup starts every attempt at once and returns how many succeeded.
func parallelSetup(t *testing.T, s *Service, tokens []string) int {
	t.Helper()
	var wg sync.WaitGroup
	var ok atomic.Int32
	start := make(chan struct{})
	for i, token := range tokens {
		wg.Add(1)
		go func() {
			defer wg.Done()
			<-start
			if _, err := s.CompleteSetup(context.Background(), token, fmt.Sprintf("admin%d", i), password); err == nil {
				ok.Add(1)
			} else if !errors.Is(err, ErrAlreadySetUp) && !errors.Is(err, ErrInvalidSetupToken) {
				t.Errorf("unexpected setup error: %v", err)
			}
		}()
	}
	close(start)
	wg.Wait()
	return int(ok.Load())
}

func TestParallelSetupWithOneTokenCreatesOneAdministrator(t *testing.T) {
	for round := range 3 {
		s, pool := fixture(t)
		token, err := s.CreateSetupToken(testCtx(t), time.Hour)
		if err != nil {
			t.Fatal(err)
		}
		tokens := make([]string, 24)
		for i := range tokens {
			tokens[i] = token
		}
		if ok := parallelSetup(t, s, tokens); ok != 1 {
			t.Fatalf("round %d: %d setups succeeded with one token", round, ok)
		}
		if n := count(t, pool, `SELECT count(*) FROM mimas.admins`); n != 1 {
			t.Fatalf("round %d: %d administrators", round, n)
		}
	}
}

func TestParallelSetupWithManyTokensCreatesOneAdministrator(t *testing.T) {
	for round := range 3 {
		s, pool := fixture(t)
		tokens := make([]string, 24)
		for i := range tokens {
			token, err := s.CreateSetupToken(testCtx(t), time.Hour)
			if err != nil {
				t.Fatal(err)
			}
			tokens[i] = token
		}
		if ok := parallelSetup(t, s, tokens); ok != 1 {
			t.Fatalf("round %d: %d setups succeeded with distinct tokens", round, ok)
		}
		if n := count(t, pool, `SELECT count(*) FROM mimas.admins`); n != 1 {
			t.Fatalf("round %d: %d administrators", round, n)
		}
	}
}

func TestSetupTokenExpiresAndHasABoundedLifetime(t *testing.T) {
	s, pool := fixture(t)
	for _, ttl := range []time.Duration{0, -time.Minute, 25 * time.Hour} {
		if _, err := s.CreateSetupToken(testCtx(t), ttl); err == nil {
			t.Fatalf("setup token with ttl %v accepted", ttl)
		}
	}
	token, err := s.CreateSetupToken(testCtx(t), time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	exec(t, pool, `UPDATE mimas.setup_tokens SET created_at = now() - interval '2 hours', expires_at = now() - interval '1 second'`)
	if _, err := s.CompleteSetup(testCtx(t), token, "admin", password); !errors.Is(err, ErrInvalidSetupToken) {
		t.Fatalf("expired setup token: %v", err)
	}
	for _, bad := range []string{"", "mimas_setup_x", strings.Replace(token, "mimas_setup_", "mimas_api_", 1)} {
		if _, err := s.CompleteSetup(testCtx(t), bad, "admin", password); !errors.Is(err, ErrInvalidSetupToken) {
			t.Fatalf("malformed setup token %q: %v", bad, err)
		}
	}
}

func TestSetupValidatesInputWithoutSpendingTheToken(t *testing.T) {
	s, _ := fixture(t)
	token, _ := s.CreateSetupToken(testCtx(t), time.Hour)
	if _, err := s.CompleteSetup(testCtx(t), token, "admin", "short"); !errors.Is(err, ErrWeakPassword) {
		t.Fatalf("weak password: %v", err)
	}
	for _, name := range []string{"", "Admin", "-admin", strings.Repeat("a", 65), "ad min"} {
		if _, err := s.CompleteSetup(testCtx(t), token, name, password); !errors.Is(err, ErrInvalidUsername) {
			t.Fatalf("username %q: %v", name, err)
		}
	}
	if _, err := s.CompleteSetup(testCtx(t), token, "admin", password); err != nil {
		t.Fatalf("token spent by refused input: %v", err)
	}
}

func TestLoginIssuesASessionWithAllScopes(t *testing.T) {
	s, _ := fixture(t)
	setUp(t, s)
	session, err := s.Login(testCtx(t), "admin", password)
	if err != nil || !strings.HasPrefix(session.Token, string(KindSession)) {
		t.Fatalf("login: %v", err)
	}
	// Without TOTP the password gives only an enrollment session (ADR-0023
	// В3-а); the full session comes with the first right code.
	if d := time.Until(session.ExpiresAt); session.Stage != StageEnrollment || d < 14*time.Minute || d > 16*time.Minute {
		t.Fatalf("password step: %s for %v, want an enrollment session for 15m", session.Stage, d)
	}
	session, _ = enable(t, s, "admin", session.Token)
	if d := time.Until(session.ExpiresAt); session.Stage != StageFull || d < 11*time.Hour || d > 13*time.Hour {
		t.Fatalf("session %s lifetime %v, want a full one for 12h", session.Stage, d)
	}
	p, err := s.Authenticate(testCtx(t), session.Token)
	if err != nil || p.Kind != KindSession || p.Username != "admin" {
		t.Fatalf("authenticate: %+v %v", p, err)
	}
	for _, scope := range Scopes() {
		if !p.Allows(scope) {
			t.Fatalf("session lacks %s", scope)
		}
	}
	for _, wrong := range [][2]string{{"admin", password + "x"}, {"nobody", password}, {"", ""}} {
		if _, err := s.Login(testCtx(t), wrong[0], wrong[1]); !errors.Is(err, ErrInvalidCredentials) {
			t.Fatalf("login %q: %v", wrong[0], err)
		}
	}
}

func TestSessionExpiresAbsolutelyAndAfterIdleTime(t *testing.T) {
	s, pool := fixture(t)
	setUp(t, s)
	absolute, p := login(t, s)
	exec(t, pool, `UPDATE mimas.admin_sessions SET created_at = now() - interval '13 hours', expires_at = now() - interval '1 second' WHERE id = $1`, p.CredentialID)
	if _, err := s.Authenticate(testCtx(t), absolute); !errors.Is(err, ErrUnauthenticated) {
		t.Fatalf("expired session: %v", err)
	}
	idle, p := login(t, s)
	exec(t, pool, `UPDATE mimas.admin_sessions SET created_at = now() - interval '1 hour', last_seen_at = now() - interval '31 minutes' WHERE id = $1`, p.CredentialID)
	if _, err := s.Authenticate(testCtx(t), idle); !errors.Is(err, ErrUnauthenticated) {
		t.Fatalf("idle session: %v", err)
	}
	active, p := login(t, s)
	exec(t, pool, `UPDATE mimas.admin_sessions SET created_at = now() - interval '1 hour', last_seen_at = now() - interval '29 minutes' WHERE id = $1`, p.CredentialID)
	if _, err := s.Authenticate(testCtx(t), active); err != nil {
		t.Fatalf("active session refused: %v", err)
	}
	if n := count(t, pool, `SELECT count(*) FROM mimas.admin_sessions WHERE id = $1 AND last_seen_at > now() - interval '1 minute'`, p.CredentialID); n != 1 {
		t.Fatal("use does not refresh the idle timer")
	}
}

func TestLogoutRevokesOnlyThatSession(t *testing.T) {
	s, _ := fixture(t)
	setUp(t, s)
	first, p := login(t, s)
	second, _ := login(t, s)
	if err := s.Logout(testCtx(t), p); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Authenticate(testCtx(t), first); !errors.Is(err, ErrUnauthenticated) {
		t.Fatalf("session after logout: %v", err)
	}
	if _, err := s.Authenticate(testCtx(t), second); err != nil {
		t.Fatalf("other session revoked by logout: %v", err)
	}
}

func TestAPITokenScopesExpiryAndRevocation(t *testing.T) {
	s, pool := fixture(t)
	setUp(t, s)
	_, admin := login(t, s)
	created, err := s.CreateAPIToken(testCtx(t), admin, APITokenRequest{Name: "billing", Scopes: []string{ScopeUsersRead}, TTL: 24 * time.Hour})
	if err != nil || !strings.HasPrefix(created.Token, string(KindAPI)) {
		t.Fatalf("create: %+v %v", created, err)
	}
	p, err := s.Authenticate(testCtx(t), created.Token)
	if err != nil || p.Kind != KindAPI || p.CredentialID != created.ID {
		t.Fatalf("authenticate: %+v %v", p, err)
	}
	if !p.Allows(ScopeUsersRead) || p.Allows(ScopeEntitlementsWrite) || p.Allows(ScopeEntitlementsRead) || p.Allows("") {
		t.Fatalf("scopes not enforced: %+v", p)
	}
	if err := s.RevokeAPIToken(testCtx(t), admin, created.ID); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Authenticate(testCtx(t), created.Token); !errors.Is(err, ErrUnauthenticated) {
		t.Fatalf("revoked token: %v", err)
	}
	if err := s.RevokeAPIToken(testCtx(t), admin, created.ID); err != nil {
		t.Fatalf("second revoke: %v", err)
	}

	expiring, _ := s.CreateAPIToken(testCtx(t), admin, APITokenRequest{Name: "expiring", Scopes: []string{ScopeUsersRead}, TTL: time.Hour})
	exec(t, pool, `UPDATE mimas.api_tokens SET created_at = now() - interval '2 hours', expires_at = now() - interval '1 second' WHERE id = $1`, expiring.ID)
	if _, err := s.Authenticate(testCtx(t), expiring.Token); !errors.Is(err, ErrUnauthenticated) {
		t.Fatalf("expired token: %v", err)
	}
	if err := s.RevokeAPIToken(testCtx(t), admin, "00000000-0000-0000-0000-000000000000"); !errors.Is(err, ErrNotFound) {
		t.Fatalf("revoke unknown: %v", err)
	}
	if err := s.RevokeAPIToken(testCtx(t), admin, "not-a-uuid"); !errors.Is(err, ErrNotFound) {
		t.Fatalf("revoke malformed id: %v", err)
	}
	list, err := s.ListAPITokens(testCtx(t), admin, "", 1000)
	if err != nil || len(list) != 2 || list[0].RevokedAt == nil && list[1].RevokedAt == nil {
		t.Fatalf("list: %+v %v", list, err)
	}
}

func TestOnlyAnAdministratorSessionManagesAPITokens(t *testing.T) {
	s, _ := fixture(t)
	setUp(t, s)
	_, admin := login(t, s)
	created, _ := s.CreateAPIToken(testCtx(t), admin, APITokenRequest{Name: "all", Scopes: Scopes(), TTL: time.Hour, Integration: "billing"})
	api, err := s.Authenticate(testCtx(t), created.Token)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := s.CreateAPIToken(testCtx(t), api, APITokenRequest{Name: "escalate", Scopes: Scopes(), TTL: time.Hour, Integration: "billing"}); !errors.Is(err, ErrForbidden) {
		t.Fatalf("API token created a token: %v", err)
	}
	if _, err := s.ListAPITokens(testCtx(t), api, "", 1000); !errors.Is(err, ErrForbidden) {
		t.Fatalf("API token listed tokens: %v", err)
	}
	if err := s.RevokeAPIToken(testCtx(t), api, created.ID); !errors.Is(err, ErrForbidden) {
		t.Fatalf("API token revoked a token: %v", err)
	}
	if err := s.Logout(testCtx(t), api); !errors.Is(err, ErrForbidden) {
		t.Fatalf("API token used logout: %v", err)
	}
}

func TestAPITokenRequestIsValidated(t *testing.T) {
	s, _ := fixture(t)
	setUp(t, s)
	_, admin := login(t, s)
	cases := []struct {
		name        string
		scopes      []string
		ttl         time.Duration
		integration string
	}{
		{"", []string{ScopeUsersRead}, time.Hour, ""},
		{strings.Repeat("n", 101), []string{ScopeUsersRead}, time.Hour, ""},
		{"x", nil, time.Hour, ""},
		{"x", []string{"admin"}, time.Hour, ""},
		{"x", []string{ScopeUsersRead, ScopeUsersRead}, time.Hour, ""},
		{"x", []string{ScopeUsersRead}, 0, ""},
		{"x", []string{ScopeUsersRead}, 367 * 24 * time.Hour, ""},
		// ADR-0018: a token for rights names the integration it writes for.
		{"x", []string{ScopeEntitlementsWrite}, time.Hour, ""},
		{"x", []string{ScopeEntitlementsRead}, time.Hour, ""},
		{"x", []string{ScopeEntitlementsWrite}, time.Hour, "Billing"},
		{"x", []string{ScopeEntitlementsWrite}, time.Hour, strings.Repeat("b", 65)},
	}
	for _, c := range cases {
		if _, err := s.CreateAPIToken(testCtx(t), admin, APITokenRequest{Name: c.name, Scopes: c.scopes, TTL: c.ttl, Integration: c.integration}); !errors.Is(err, ErrInvalidRequest) {
			t.Fatalf("%q %v %v accepted: %v", c.name, c.scopes, c.ttl, err)
		}
	}
}

func TestAuthenticateRefusesMalformedUnknownAndSetupTokens(t *testing.T) {
	s, _ := fixture(t)
	setupToken, _ := s.CreateSetupToken(testCtx(t), time.Hour)
	unknown, _ := newToken(KindSession)
	unknownAPI, _ := newToken(KindAPI)
	for _, token := range []string{"", "Bearer", "mimas_ses_", unknown, unknownAPI, setupToken} {
		if _, err := s.Authenticate(testCtx(t), token); !errors.Is(err, ErrUnauthenticated) {
			t.Fatalf("token %q authenticated: %v", token, err)
		}
	}
}

func TestLoginIsLockedAfterRepeatedFailuresEvenWithTheRightPassword(t *testing.T) {
	s, pool := fixture(t)
	setUp(t, s)
	for i := range DefaultPolicy().MaxFailures {
		if _, err := s.Login(testCtx(t), "admin", "wrong password "+fmt.Sprint(i)); !errors.Is(err, ErrInvalidCredentials) {
			t.Fatalf("attempt %d: %v", i, err)
		}
	}
	_, err := s.Login(testCtx(t), "admin", password)
	var locked *LockedError
	if !errors.As(err, &locked) || locked.RetryAfter <= 0 || locked.RetryAfter > DefaultPolicy().Lockout {
		t.Fatalf("right password after %d failures: %v", DefaultPolicy().MaxFailures, err)
	}
	// The lock lives in the database: a restarted panel keeps it.
	restarted := newTestService(t, pool, DefaultPolicy())
	if _, err := restarted.Login(testCtx(t), "admin", password); !errors.As(err, &locked) {
		t.Fatalf("lock lost on restart: %v", err)
	}
	exec(t, pool, `UPDATE mimas.login_throttle SET locked_until = now() - interval '1 second', window_started_at = now() - interval '1 hour'`)
	if _, err := restarted.Login(testCtx(t), "admin", password); err != nil {
		t.Fatalf("login after the lock expired: %v", err)
	}
	// The counter is kept under a key of the name, not the name (Codex review
	// of #38); a successful login removes it.
	if n := count(t, pool, `SELECT count(*) FROM mimas.login_throttle`); n != 0 {
		t.Fatal("successful login does not reset the failure counter")
	}
}

func TestParallelGuessesAreCappedBeforeAnyPasswordIsHashed(t *testing.T) {
	s, _ := fixture(t)
	setUp(t, s)
	var hashed atomic.Int32
	verify := s.verify
	s.verify = func(stored, candidate string) (bool, error) {
		hashed.Add(1)
		return verify(stored, candidate)
	}
	var wg sync.WaitGroup
	var invalid, locked atomic.Int32
	start := make(chan struct{})
	for i := range 40 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			<-start
			_, err := s.Login(context.Background(), "admin", fmt.Sprintf("guess number %d", i))
			var l *LockedError
			switch {
			case errors.Is(err, ErrInvalidCredentials):
				invalid.Add(1)
			case errors.As(err, &l):
				locked.Add(1)
			default:
				t.Errorf("guess %d: %v", i, err)
			}
		}()
	}
	close(start)
	wg.Wait()
	limit := int32(DefaultPolicy().MaxFailures)
	if invalid.Load() != limit || hashed.Load() != limit || locked.Load() != 40-limit {
		t.Fatalf("40 parallel guesses: %d checked, %d hashed, %d locked; want %d checked", invalid.Load(), hashed.Load(), locked.Load(), limit)
	}
}

func TestUnknownUsernamesAreThrottledLikeKnownOnes(t *testing.T) {
	s, _ := fixture(t)
	setUp(t, s)
	var hashed atomic.Int32
	verify := s.verify
	s.verify = func(stored, candidate string) (bool, error) {
		hashed.Add(1)
		return verify(stored, candidate)
	}
	for range DefaultPolicy().MaxFailures {
		if _, err := s.Login(testCtx(t), "ghost", password); !errors.Is(err, ErrInvalidCredentials) {
			t.Fatal(err)
		}
	}
	if hashed.Load() != int32(DefaultPolicy().MaxFailures) {
		t.Fatal("an unknown username is answered without hashing: timing reveals which names exist")
	}
	var locked *LockedError
	if _, err := s.Login(testCtx(t), "ghost", password); !errors.As(err, &locked) {
		t.Fatalf("unknown username never locks, so the lock reveals real names: %v", err)
	}
}

func TestSuccessfulLoginResetsTheFailureCount(t *testing.T) {
	s, _ := fixture(t)
	setUp(t, s)
	for range 2 {
		for range DefaultPolicy().MaxFailures - 1 {
			if _, err := s.Login(testCtx(t), "admin", "wrong password!"); !errors.Is(err, ErrInvalidCredentials) {
				t.Fatal(err)
			}
		}
		if _, err := s.Login(testCtx(t), "admin", password); err != nil {
			t.Fatalf("right password: %v", err)
		}
	}
}

func TestPasswordHashingConcurrencyIsBounded(t *testing.T) {
	pool := migratedPool(t)
	policy := DefaultPolicy()
	policy.MaxConcurrentHashes, policy.HashWait = 2, 200*time.Millisecond
	s := newTestService(t, pool, policy)
	setUp(t, s)
	release := make(chan struct{})
	entered := make(chan struct{}, 3)
	s.verify = func(string, string) (bool, error) {
		entered <- struct{}{}
		<-release
		return false, nil
	}
	defer close(release) // never leave a hash blocked, even when the test fails
	results := make(chan error, 3)
	for i := range 2 {
		go func() {
			_, err := s.Login(context.Background(), fmt.Sprintf("user%d", i), password)
			results <- err
		}()
	}
	<-entered
	<-entered
	go func() {
		_, err := s.Login(context.Background(), "user9", password)
		results <- err
	}()
	select {
	case err := <-results:
		if !errors.Is(err, ErrBusy) {
			t.Fatalf("third concurrent hash: %v", err)
		}
	case <-entered:
		t.Fatal("a third PBKDF2 computation started while two were running")
	case <-time.After(10 * time.Second):
		t.Fatal("third login neither refused nor started")
	}
}

func TestDatabaseHoldsNoPlaintextSecrets(t *testing.T) {
	s, pool := fixture(t)
	setupToken, _ := s.CreateSetupToken(testCtx(t), time.Hour)
	if _, err := s.CompleteSetup(testCtx(t), setupToken, "admin", password); err != nil {
		t.Fatal(err)
	}
	sessionToken, admin := login(t, s)
	api, _ := s.CreateAPIToken(testCtx(t), admin, APITokenRequest{Name: "billing", Scopes: []string{ScopeUsersRead}, TTL: time.Hour})
	_, _ = s.Login(testCtx(t), "admin", "a wrong password here")
	rows, err := pool.Query(testCtx(t), `SELECT row_to_json(t)::text FROM mimas.admins t
		UNION ALL SELECT row_to_json(t)::text FROM mimas.setup_tokens t
		UNION ALL SELECT row_to_json(t)::text FROM mimas.panel_setup t
		UNION ALL SELECT row_to_json(t)::text FROM mimas.admin_sessions t
		UNION ALL SELECT row_to_json(t)::text FROM mimas.api_tokens t
		UNION ALL SELECT row_to_json(t)::text FROM mimas.login_throttle t`)
	if err != nil {
		t.Fatal(err)
	}
	defer rows.Close()
	var dump strings.Builder
	for rows.Next() {
		var line string
		if err := rows.Scan(&line); err != nil {
			t.Fatal(err)
		}
		dump.WriteString(line + "\n")
	}
	for _, secret := range []string{password, "a wrong password here", setupToken, setupToken[len(KindSetup):],
		sessionToken, sessionToken[len(KindSession):], api.Token, api.Token[len(KindAPI):]} {
		if strings.Contains(dump.String(), secret) {
			t.Fatalf("database holds a plaintext secret:\n%s", dump.String())
		}
	}
	if !strings.Contains(dump.String(), "pbkdf2-sha256$") {
		t.Fatal("dump did not include the password hash; the check above saw nothing")
	}
}

func TestFailuresOutsideTheWindowAreForgotten(t *testing.T) {
	s, pool := fixture(t)
	setUp(t, s)
	for range DefaultPolicy().MaxFailures {
		if _, err := s.Login(testCtx(t), "admin", "wrong password!"); !errors.Is(err, ErrInvalidCredentials) {
			t.Fatal(err)
		}
	}
	exec(t, pool, `UPDATE mimas.login_throttle SET window_started_at = now() - interval '16 minutes'`)
	for range DefaultPolicy().MaxFailures - 1 {
		if _, err := s.Login(testCtx(t), "admin", "wrong password!"); !errors.Is(err, ErrInvalidCredentials) {
			t.Fatalf("failure in a new window: %v", err)
		}
	}
	if _, err := s.Login(testCtx(t), "admin", password); err != nil {
		t.Fatalf("old failures still counted: %v", err)
	}
}

func TestTheDummyPasswordNeverLogsIn(t *testing.T) {
	s, _ := fixture(t)
	setUp(t, s)
	if _, err := s.Login(testCtx(t), "nobody", dummyPassword); !errors.Is(err, ErrInvalidCredentials) {
		t.Fatalf("unknown username with the timing password: %v", err)
	}
}

func TestWrongSetupTokenCostsNoPasswordHash(t *testing.T) {
	s, pool := fixture(t)
	var hashed atomic.Int32
	s.newHash = func(p string) (string, error) {
		hashed.Add(1)
		return fast.Hash(p)
	}
	expired, _ := s.CreateSetupToken(testCtx(t), time.Hour)
	exec(t, pool, `UPDATE mimas.setup_tokens SET created_at = now() - interval '2 hours', expires_at = now() - interval '1 second'`)
	unknown, _ := newToken(KindSetup)
	for _, token := range []string{unknown, expired} {
		if _, err := s.CompleteSetup(testCtx(t), token, "admin", password); !errors.Is(err, ErrInvalidSetupToken) {
			t.Fatal(err)
		}
	}
	if hashed.Load() != 0 {
		t.Fatalf("%d PBKDF2 computations for invalid setup tokens", hashed.Load())
	}
	valid, _ := s.CreateSetupToken(testCtx(t), time.Hour)
	if _, err := s.CompleteSetup(testCtx(t), valid, "admin", password); err != nil || hashed.Load() != 1 {
		t.Fatalf("valid setup: %v, %d hashes", err, hashed.Load())
	}
}

// Found while writing step 3: the failure window (15 min) ends before a lock
// set late in it (15 min from the lock), and a reset of the counter then
// reopened the login early.
func TestLockOutlivesTheFailureWindow(t *testing.T) {
	s, pool := fixture(t)
	setUp(t, s)
	for range DefaultPolicy().MaxFailures + 1 {
		_, _ = s.Login(testCtx(t), "admin", "wrong password!")
	}
	exec(t, pool, `UPDATE mimas.login_throttle SET window_started_at = now() - interval '16 minutes'`)
	var locked *LockedError
	if _, err := s.Login(testCtx(t), "admin", password); !errors.As(err, &locked) {
		t.Fatalf("lock ended with the failure window: %v", err)
	}
}

// The pre-check and the transaction are separated by the PBKDF2 computation
// (hundreds of milliseconds at production cost). A token that expires in that
// gap must not create an administrator: the transaction re-checks the expiry.
func TestSetupTokenExpiringBetweenPreCheckAndTransactionIsRefused(t *testing.T) {
	s, pool := fixture(t)
	token, err := s.CreateSetupToken(testCtx(t), time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	s.newHash = func(p string) (string, error) {
		exec(t, pool, `UPDATE mimas.setup_tokens SET created_at = now() - interval '2 hours', expires_at = now() - interval '1 second'`)
		return fast.Hash(p)
	}
	if _, err := s.CompleteSetup(testCtx(t), token, "admin", password); !errors.Is(err, ErrInvalidSetupToken) {
		t.Fatalf("token expired during hashing: %v", err)
	}
	if n := count(t, pool, `SELECT count(*) FROM mimas.admins`); n != 0 {
		t.Fatalf("%d administrators created with an expired token", n)
	}
	if n := count(t, pool, `SELECT count(*) FROM mimas.panel_setup`); n != 0 {
		t.Fatal("setup recorded as completed with an expired token")
	}
}

func TestRightsTokenCarriesItsIntegration(t *testing.T) {
	s, pool := fixture(t)
	setUp(t, s)
	_, admin := login(t, s)
	created, err := s.CreateAPIToken(testCtx(t), admin, APITokenRequest{Name: "panel", Scopes: []string{ScopeEntitlementsWrite}, TTL: time.Hour, Integration: "billing"})
	if err != nil {
		t.Fatal(err)
	}
	p, err := s.Authenticate(testCtx(t), created.Token)
	if err != nil || p.Integration != "billing" {
		t.Fatalf("integration of the token: %+v %v", p, err)
	}
	if _, admin2 := login(t, s); admin2.Integration != "" {
		t.Fatal("an administrator session acts for an integration")
	}
	// The database refuses a rights token without an integration on its own.
	_, err = pool.Exec(testCtx(t), `INSERT INTO mimas.api_tokens (name, token_hash, scopes, created_by, expires_at)
		SELECT 'x', $1, ARRAY['entitlements:write'], id, now() + interval '1 hour' FROM mimas.admins`, make([]byte, 32))
	if sqlState(err) != "23514" {
		t.Fatalf("rights token without integration accepted by the database: %v", err)
	}
}

// The same class as the Codex finding on node enrollment (PR #24): a setup
// token that expires while the setup transaction waits for its row lock
// must be refused; now() would still be the transaction start time.
func TestSetupRefusesATokenThatExpiredDuringALockWait(t *testing.T) {
	s, pool := fixture(t)
	ctx := testCtx(t)
	token, err := s.CreateSetupToken(ctx, time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	exec(t, pool, `UPDATE mimas.setup_tokens SET expires_at = clock_timestamp() + interval '3 seconds'`)
	blocker, err := pool.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer blocker.Rollback(context.Background())
	if _, err := blocker.Exec(ctx, `SELECT id FROM mimas.setup_tokens FOR UPDATE`); err != nil {
		t.Fatal(err)
	}
	done := make(chan error, 1)
	go func() {
		_, err := s.CompleteSetup(ctx, token, "admin", password)
		done <- err
	}()
	deadline := time.Now().Add(2 * time.Second)
	for {
		var waiting bool
		if err := pool.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database()
			AND wait_event_type = 'Lock' AND query LIKE '%mimas.setup_tokens%')`).Scan(&waiting); err != nil {
			t.Fatal(err)
		}
		if waiting {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("setup did not reach the expected lock wait")
		}
		time.Sleep(20 * time.Millisecond)
	}
	for {
		var expired bool
		if err := pool.QueryRow(ctx, `SELECT clock_timestamp() > expires_at FROM mimas.setup_tokens`).Scan(&expired); err != nil {
			t.Fatal(err)
		}
		if expired {
			break
		}
		time.Sleep(20 * time.Millisecond)
	}
	if err := blocker.Rollback(ctx); err != nil {
		t.Fatal(err)
	}
	if err := <-done; !errors.Is(err, ErrInvalidSetupToken) {
		t.Fatalf("setup token expired during the lock wait: %v", err)
	}
	if n := count(t, pool, `SELECT count(*) FROM mimas.admins`); n != 0 {
		t.Fatalf("%d administrators created with an expired token", n)
	}
}

// Issue #82: Authenticate only reads an API token; MarkTokenUsed records the
// use of an accepted request and checks revocation and expiry again, so a
// token revoked meanwhile is refused.
func TestAPITokenUseIsRecordedOnlyWhenMarked(t *testing.T) {
	s, pool := fixture(t)
	setUp(t, s)
	_, admin := login(t, s)
	lastUsed := func(id string) bool {
		var used bool
		if err := pool.QueryRow(testCtx(t), `SELECT last_used_at IS NOT NULL FROM mimas.api_tokens WHERE id = $1`, id).Scan(&used); err != nil {
			t.Fatal(err)
		}
		return used
	}
	created, err := s.CreateAPIToken(testCtx(t), admin, APITokenRequest{Name: "billing", Scopes: []string{ScopeUsersRead}, TTL: time.Hour})
	if err != nil {
		t.Fatal(err)
	}
	p, err := s.Authenticate(testCtx(t), created.Token)
	if err != nil {
		t.Fatal(err)
	}
	if lastUsed(created.ID) {
		t.Fatal("authentication alone recorded a use")
	}
	if err := s.MarkTokenUsed(testCtx(t), p); err != nil {
		t.Fatal(err)
	}
	if !lastUsed(created.ID) {
		t.Fatal("the use was not recorded")
	}
	if err := s.RevokeAPIToken(testCtx(t), admin, created.ID); err != nil {
		t.Fatal(err)
	}
	if err := s.MarkTokenUsed(testCtx(t), p); !errors.Is(err, ErrUnauthenticated) {
		t.Fatalf("a token revoked after authentication: %v", err)
	}

	expiring, _ := s.CreateAPIToken(testCtx(t), admin, APITokenRequest{Name: "expiring", Scopes: []string{ScopeUsersRead}, TTL: time.Hour})
	q, err := s.Authenticate(testCtx(t), expiring.Token)
	if err != nil {
		t.Fatal(err)
	}
	exec(t, pool, `UPDATE mimas.api_tokens SET created_at = now() - interval '2 hours', expires_at = now() - interval '1 second' WHERE id = $1`, expiring.ID)
	if err := s.MarkTokenUsed(testCtx(t), q); !errors.Is(err, ErrUnauthenticated) {
		t.Fatalf("a token expired after authentication: %v", err)
	}
	if lastUsed(expiring.ID) {
		t.Fatal("an expired token recorded a use")
	}
}
