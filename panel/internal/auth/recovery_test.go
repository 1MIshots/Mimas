package auth

import (
	"context"
	"errors"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/alerts"
)

// ADR-0026 п. 8–9 (A2 step 10г): a one-time token made on the host lets an
// account set a new password; its TOTP and recovery codes are reset, every
// session ends, the name's lockout is cleared, and the audit names the host.

const newPassword = "a brand new passphrase for the panel"

func TestRecoveryResetsTheAccount(t *testing.T) {
	s, pool := fixture(t)
	session, _ := enabledAdmin(t, s)
	// Lock the name out with wrong passwords.
	var locked *LockedError
	for range 20 {
		if _, err := s.Login(testCtx(t), "admin", "a wrong password"); errors.As(err, &locked) {
			break
		}
	}
	if locked == nil {
		t.Fatal("the name was not locked out")
	}
	token, err := s.CreateRecoveryToken(testCtx(t), "admin", time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.HasPrefix(token, string(KindRecovery)) {
		t.Fatalf("recovery token shape: %q", token)
	}
	if kind, ok := TokenKind(token); ok && kind == KindSession {
		t.Fatal("a recovery token passes for a session")
	}
	name, err := s.Recover(testCtx(t), token, newPassword)
	if err != nil || name != "admin" {
		t.Fatalf("recover: %q %v", name, err)
	}
	if _, err := s.Authenticate(testCtx(t), session.Token); err == nil {
		t.Fatal("a session from before the recovery still works")
	}
	for _, table := range []string{"admin_totp", "admin_recovery_codes"} {
		if n := count(t, pool, `SELECT count(*) FROM mimas.`+table); n != 0 {
			t.Fatalf("%d rows left in %s", n, table)
		}
	}
	if n := count(t, pool, `SELECT count(*) FROM mimas.login_throttle`); n != 0 {
		t.Fatalf("the lockout of the name was not cleared: %d counters", n)
	}
	if _, err := s.Login(testCtx(t), "admin", password); !errors.Is(err, ErrInvalidCredentials) {
		t.Fatalf("the old password: %v", err)
	}
	next, err := s.Login(testCtx(t), "admin", newPassword)
	if err != nil || next.Stage != StageEnrollment {
		t.Fatalf("the new password must lead to enrolling TOTP again: %+v %v", next, err)
	}
	if _, err := s.Recover(testCtx(t), token, newPassword); !errors.Is(err, ErrInvalidRecoveryToken) {
		t.Fatalf("a spent token: %v", err)
	}
	for action, want := range map[string]int{"recovery_token.create": 1, "admin.recover": 1} {
		if n := count(t, pool, `SELECT count(*) FROM mimas.audit_events WHERE action = $1 AND actor_kind = 'host'`, action); n != want {
			t.Fatalf("%d %s events by the host, want %d", n, action, want)
		}
	}
	if n := count(t, pool, `SELECT count(*) FROM mimas.audit_events WHERE details::text LIKE '%' || $1 || '%'`, token[len(KindRecovery):]); n != 0 {
		t.Fatal("the token reached the audit")
	}
}

func TestRecoveryTokenIsBoundedAndExpires(t *testing.T) {
	s, pool := fixture(t)
	setUp(t, s)
	for _, ttl := range []time.Duration{0, -time.Minute, 25 * time.Hour} {
		if _, err := s.CreateRecoveryToken(testCtx(t), "admin", ttl); err == nil {
			t.Fatalf("lifetime %v accepted", ttl)
		}
	}
	if _, err := s.CreateRecoveryToken(testCtx(t), "nobody", time.Hour); !errors.Is(err, ErrNotFound) {
		t.Fatalf("an unknown account: %v", err)
	}
	token, err := s.CreateRecoveryToken(testCtx(t), "admin", time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	exec(t, pool, `UPDATE mimas.recovery_tokens SET created_at = now() - interval '2 hours', expires_at = now() - interval '1 second'`)
	if _, err := s.Recover(testCtx(t), token, newPassword); !errors.Is(err, ErrInvalidRecoveryToken) {
		t.Fatalf("an expired token: %v", err)
	}
	for _, bad := range []string{"", "mimas_recovery_x", strings.Replace(token, string(KindRecovery), string(KindSetup), 1)} {
		if _, err := s.Recover(testCtx(t), bad, newPassword); !errors.Is(err, ErrInvalidRecoveryToken) {
			t.Fatalf("a malformed token %q: %v", bad, err)
		}
	}
	// The password still works: nothing changed.
	if _, err := s.Login(testCtx(t), "admin", password); err != nil {
		t.Fatalf("a refused recovery changed the account: %v", err)
	}
}

func TestRecoveryChecksThePasswordWithoutSpendingTheToken(t *testing.T) {
	s, _ := fixture(t)
	setUp(t, s)
	token, err := s.CreateRecoveryToken(testCtx(t), "admin", time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := s.Recover(testCtx(t), token, "short"); !errors.Is(err, ErrWeakPassword) {
		t.Fatalf("a weak password: %v", err)
	}
	if _, err := s.Recover(testCtx(t), token, newPassword); err != nil {
		t.Fatalf("the token was spent by a refused password: %v", err)
	}
}

// A disabled account is not brought back by a recovery token: disabling
// is an administrator's decision, not a lost password.
func TestRecoveryLeavesADisabledAccountDisabled(t *testing.T) {
	s, pool := fixture(t)
	setUp(t, s)
	exec(t, pool, `INSERT INTO mimas.admins (username, password_hash, role) SELECT 'operator', password_hash, 'operator' FROM mimas.admins WHERE username = 'admin'`)
	token, err := s.CreateRecoveryToken(testCtx(t), "operator", time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	exec(t, pool, `UPDATE mimas.admins SET disabled_at = now() WHERE username = 'operator'`)
	if _, err := s.Recover(testCtx(t), token, newPassword); !errors.Is(err, ErrInvalidRecoveryToken) {
		t.Fatalf("recovery of a disabled account: %v", err)
	}
	if _, err := s.CreateRecoveryToken(testCtx(t), "operator", time.Hour); !errors.Is(err, ErrNotFound) {
		t.Fatalf("a token for a disabled account: %v", err)
	}
}

func TestParallelRecoveryWithOneTokenSucceedsOnce(t *testing.T) {
	s, _ := fixture(t)
	setUp(t, s)
	token, err := s.CreateRecoveryToken(testCtx(t), "admin", time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	var wg sync.WaitGroup
	var mu sync.Mutex
	wins := 0
	for range 8 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if _, err := s.Recover(testCtx(t), token, newPassword); err == nil {
				mu.Lock()
				wins++
				mu.Unlock()
			}
		}()
	}
	wg.Wait()
	if wins != 1 {
		t.Fatalf("%d recoveries with one token, want 1", wins)
	}
}

// As with setup tokens: a recovery token that expires while the recovery
// waits for its row lock is refused; now() would still be the start of the
// transaction, and a condition checked before the wait is not checked again
// when the other transaction leaves the row unchanged.
func TestRecoveryRefusesATokenThatExpiredDuringALockWait(t *testing.T) {
	s, pool := fixture(t)
	ctx := testCtx(t)
	setUp(t, s)
	token, err := s.CreateRecoveryToken(ctx, "admin", time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	exec(t, pool, `UPDATE mimas.recovery_tokens SET expires_at = clock_timestamp() + interval '3 seconds'`)
	blocker, err := pool.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer blocker.Rollback(context.Background())
	if _, err := blocker.Exec(ctx, `SELECT id FROM mimas.recovery_tokens FOR UPDATE`); err != nil {
		t.Fatal(err)
	}
	done := make(chan error, 1)
	go func() {
		_, err := s.Recover(ctx, token, newPassword)
		done <- err
	}()
	deadline := time.Now().Add(2 * time.Second)
	for {
		var waiting bool
		if err := pool.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database()
			AND wait_event_type = 'Lock' AND query LIKE '%mimas.recovery_tokens%')`).Scan(&waiting); err != nil {
			t.Fatal(err)
		}
		if waiting {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("the recovery did not reach the expected lock wait")
		}
		time.Sleep(20 * time.Millisecond)
	}
	for {
		var expired bool
		if err := pool.QueryRow(ctx, `SELECT clock_timestamp() > expires_at FROM mimas.recovery_tokens`).Scan(&expired); err != nil {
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
	if err := <-done; !errors.Is(err, ErrInvalidRecoveryToken) {
		t.Fatalf("a token that expired during the lock wait: %v", err)
	}
	if _, err := s.Login(ctx, "admin", password); err != nil {
		t.Fatalf("the refused recovery changed the password: %v", err)
	}
}

// ADR-0026 п. 9 (A2 step 10г-2): a recovery stays in "needs attention"
// until an Administrator marks it as seen; a refused one raises nothing.
func TestARecoveryNeedsAttention(t *testing.T) {
	s, pool := fixture(t)
	setUp(t, s)
	token, err := s.CreateRecoveryToken(testCtx(t), "admin", time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := s.Recover(testCtx(t), token, "short"); err == nil {
		t.Fatal("a weak password was accepted")
	}
	if n := count(t, pool, `SELECT count(*) FROM mimas.alerts`); n != 0 {
		t.Fatalf("a refused recovery raised %d alerts", n)
	}
	if _, err := s.Recover(testCtx(t), token, newPassword); err != nil {
		t.Fatal(err)
	}
	list, err := alerts.New(pool).List(testCtx(t), alerts.StateOpen, "", 10)
	if err != nil {
		t.Fatal(err)
	}
	var adminID string
	if err := pool.QueryRow(testCtx(t), `SELECT id FROM mimas.admins WHERE username = 'admin'`).Scan(&adminID); err != nil {
		t.Fatal(err)
	}
	if len(list) != 1 || list[0].Code != alerts.CodeAdminRecovered || list[0].ResourceKind != "admin" ||
		list[0].ResourceID != adminID || list[0].Details["username"] != "admin" {
		t.Fatalf("needs attention after a recovery: %+v", list)
	}
}
