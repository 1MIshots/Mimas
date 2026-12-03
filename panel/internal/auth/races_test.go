package auth

import (
	"context"
	"errors"
	"sync/atomic"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"
)

// Codex review of #43: authentication, login and the guard of the last
// administrator must agree with changes that other transactions make at the
// same moment. Each test holds a real transaction open, waits until the
// operation under test is really blocked by it (pg_blocking_pids), then
// commits — no reliance on a lucky interleaving.

// waitBlockedBy waits until some session waits for the backend pid.
func waitBlockedBy(t *testing.T, pool *pgxpool.Pool, pid int32) {
	t.Helper()
	deadline := time.Now().Add(10 * time.Second)
	for {
		var blocked bool
		if err := pool.QueryRow(testCtx(t), `SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE $1::integer = ANY(pg_blocking_pids(pid)))`, pid).
			Scan(&blocked); err != nil {
			t.Fatal(err)
		}
		if blocked {
			return
		}
		if time.Now().After(deadline) {
			t.Fatal("the operation did not wait for the open transaction")
		}
		time.Sleep(10 * time.Millisecond)
	}
}

// heldTx opens an application transaction and runs sqls in it; the caller
// commits it.
func heldTx(t *testing.T, pool *pgxpool.Pool, sqls ...func(pgx.Tx) error) (pgx.Tx, int32) {
	t.Helper()
	tx, err := pool.Begin(testCtx(t))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = tx.Rollback(context.Background()) })
	var pid int32
	if err := tx.QueryRow(testCtx(t), `SELECT pg_backend_pid()`).Scan(&pid); err != nil {
		t.Fatal(err)
	}
	for _, run := range sqls {
		if err := run(tx); err != nil {
			t.Fatal(err)
		}
	}
	return tx, pid
}

func step(sql string, args ...any) func(pgx.Tx) error {
	return func(tx pgx.Tx) error {
		_, err := tx.Exec(context.Background(), sql, args...)
		return err
	}
}

// A role change or disabling (what UpdateAdmin does: change the account,
// revoke its sessions, one transaction) that commits while a cookie request
// is authenticated refuses that request.
func TestCookieAuthenticationWaitsForARoleChangeAndDisabling(t *testing.T) {
	for name, change := range map[string]string{
		"role change": `UPDATE mimas.admins SET role = 'read_only' WHERE username = 'olga'`,
		"disabling":   `UPDATE mimas.admins SET disabled_at = now() WHERE username = 'olga'`,
	} {
		t.Run(name, func(t *testing.T) {
			app, _ := migratedPools(t)
			s := newTestService(t, app, DefaultPolicy())
			setUp(t, s)
			if _, err := s.CreateAdmin(testCtx(t), "olga", password, RoleOperator); err != nil {
				t.Fatal(err)
			}
			web, err := s.LoginWeb(testCtx(t), "olga", password)
			if err != nil {
				t.Fatal(err)
			}
			tx, pid := heldTx(t, app, step(change),
				step(`UPDATE mimas.admin_sessions SET revoked_at = now() WHERE admin_id = (SELECT id FROM mimas.admins WHERE username = 'olga')`))
			done := make(chan error, 1)
			go func() {
				_, err := s.AuthenticateCookie(testCtx(t), web.Token, web.CSRF, true)
				done <- err
			}()
			waitBlockedBy(t, app, pid)
			if err := tx.Commit(testCtx(t)); err != nil {
				t.Fatal(err)
			}
			if err := <-done; !errors.Is(err, ErrUnauthenticated) {
				t.Fatalf("authentication after a committed %s: %v", name, err)
			}
		})
	}
}

// A request with a wrong CSRF token does not extend the session's life.
func TestAWrongCSRFTokenDoesNotExtendTheSession(t *testing.T) {
	app, owner := migratedPools(t)
	s := newTestService(t, app, DefaultPolicy())
	setUp(t, s)
	web, err := s.LoginWeb(testCtx(t), "admin", password)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := owner.Exec(testCtx(t), `UPDATE mimas.admin_sessions SET last_seen_at = now() - interval '10 minutes'`); err != nil {
		t.Fatal(err)
	}
	other, err := s.LoginWeb(testCtx(t), "admin", password)
	if err != nil {
		t.Fatal(err)
	}
	for _, csrf := range []string{other.CSRF, "", "mimas_csrf_bad"} {
		if _, err := s.AuthenticateCookie(testCtx(t), web.Token, csrf, true); !errors.Is(err, ErrCSRF) {
			t.Fatalf("wrong CSRF token %q: %v", csrf, err)
		}
	}
	var idle time.Duration
	var seconds float64
	if err := owner.QueryRow(testCtx(t), `SELECT extract(epoch FROM now() - last_seen_at)::float8 FROM mimas.admin_sessions
		WHERE token_hash = $1`, digest(web.Token)).Scan(&seconds); err != nil {
		t.Fatal(err)
	}
	if idle = time.Duration(seconds * float64(time.Second)); idle < 9*time.Minute {
		t.Fatalf("a refused request moved the session's last use: idle %s", idle)
	}
}

// pausedLogin starts a login that stops right after its password check
// (the existing test seam), so the test can change the account meanwhile.
func pausedLogin(t *testing.T, s *Service, login func() (Session, error)) (started chan struct{}, release func(), done chan loginResult) {
	t.Helper()
	started, gate := make(chan struct{}), make(chan struct{})
	verify := s.verify
	var calls atomic.Int32
	s.verify = func(stored, input string) (bool, error) {
		ok, err := verify(stored, input)
		if calls.Add(1) == 1 {
			close(started)
			<-gate
		}
		return ok, err
	}
	var released atomic.Bool
	release = func() {
		if released.CompareAndSwap(false, true) {
			close(gate)
		}
	}
	t.Cleanup(release)
	done = make(chan loginResult, 1)
	go func() {
		session, err := login()
		done <- loginResult{session, err}
	}()
	select {
	case <-started:
	case <-time.After(10 * time.Second):
		t.Fatal("login did not reach the password check")
	}
	return started, release, done
}

type loginResult struct {
	session Session
	err     error
}

func adminIDOf(t *testing.T, pool *pgxpool.Pool, username string) string {
	t.Helper()
	var id string
	if err := pool.QueryRow(testCtx(t), `SELECT id::text FROM mimas.admins WHERE username = $1`, username).Scan(&id); err != nil {
		t.Fatal(err)
	}
	return id
}

// A login whose password was checked before the account was disabled or
// got another role ends with no session, or with the new role.
func TestALoginAgreesWithAConcurrentDisablingOrRoleChange(t *testing.T) {
	t.Run("disabling", func(t *testing.T) {
		app, _ := migratedPools(t)
		s := newTestService(t, app, DefaultPolicy())
		setUp(t, s)
		if _, err := s.CreateAdmin(testCtx(t), "olga", password, RoleOperator); err != nil {
			t.Fatal(err)
		}
		_, release, done := pausedLogin(t, s, func() (Session, error) { return s.Login(testCtx(t), "olga", password) })
		yes := true
		if err := s.UpdateAdmin(testCtx(t), adminIDOf(t, app, "olga"), AdminChange{Disabled: &yes}); err != nil {
			t.Fatal(err)
		}
		release()
		// No session is issued at all, not even one that is refused later.
		if got := <-done; !errors.Is(got.err, ErrInvalidCredentials) {
			t.Fatalf("login of an account disabled meanwhile: %v", got.err)
		}
	})
	t.Run("role change", func(t *testing.T) {
		app, _ := migratedPools(t)
		s := newTestService(t, app, DefaultPolicy())
		setUp(t, s)
		if _, err := s.CreateAdmin(testCtx(t), "olga", password, RoleOperator); err != nil {
			t.Fatal(err)
		}
		_, release, done := pausedLogin(t, s, func() (Session, error) { return s.Login(testCtx(t), "olga", password) })
		readOnly := RoleReadOnly
		if err := s.UpdateAdmin(testCtx(t), adminIDOf(t, app, "olga"), AdminChange{Role: &readOnly}); err != nil {
			t.Fatal(err)
		}
		release()
		got := <-done
		if got.err != nil {
			return // refused: also safe
		}
		p, err := s.Authenticate(testCtx(t), got.session.Token)
		if err == nil && p.Role != RoleReadOnly {
			t.Fatalf("a session with the old role %s after a committed role change", p.Role)
		}
		if err == nil && got.session.Role != RoleReadOnly {
			t.Fatalf("the login reply names %q, not the role at commit", got.session.Role)
		}
	})
}

// The browser login has the same guard as the Bearer one (Codex finding,
// other transport).
func TestAnOldPasswordBrowserLoginAfterAPasswordChangeIsRefused(t *testing.T) {
	app, _ := migratedPools(t)
	s := newTestService(t, app, DefaultPolicy())
	setUp(t, s)
	current, err := s.Login(testCtx(t), "admin", password)
	if err != nil {
		t.Fatal(err)
	}
	p, err := s.Authenticate(testCtx(t), current.Token)
	if err != nil {
		t.Fatal(err)
	}
	_, release, done := pausedLogin(t, s, func() (Session, error) { return s.LoginWeb(testCtx(t), "admin", password) })
	if err := s.ChangePassword(testCtx(t), p, password, "a new password after the browser login began"); err != nil {
		t.Fatal(err)
	}
	release()
	got := <-done
	if got.err == nil {
		if _, err := s.AuthenticateCookie(testCtx(t), got.session.Token, got.session.CSRF, true); err == nil {
			t.Fatal("an old-password browser login got a usable session after the password change")
		}
	}
}

// A password change still open when the login creates its session: the
// login waits for it and then refuses (it holds the account row).
func TestALoginWaitsForAnUncommittedPasswordChange(t *testing.T) {
	app, _ := migratedPools(t)
	s := newTestService(t, app, DefaultPolicy())
	setUp(t, s)
	next, err := fast.Hash("a password that replaces the first one")
	if err != nil {
		t.Fatal(err)
	}
	_, release, done := pausedLogin(t, s, func() (Session, error) { return s.Login(testCtx(t), "admin", password) })
	tx, pid := heldTx(t, app, step(`UPDATE mimas.admins SET password_hash = $1 WHERE username = 'admin'`, next),
		step(`UPDATE mimas.admin_sessions SET revoked_at = now() WHERE revoked_at IS NULL`))
	release()
	waitBlockedBy(t, app, pid)
	if err := tx.Commit(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	got := <-done
	if !errors.Is(got.err, ErrInvalidCredentials) {
		t.Fatalf("login with the replaced password: %v", got.err)
	}
}

// The database's own guard: while one application transaction changes an
// administrator, another one that tries to disable the other administrator
// is refused at once (the trigger serializes such changes); afterwards the
// guard sees the committed state.
func TestTheDatabaseSerializesConcurrentDisabling(t *testing.T) {
	app, _ := migratedPools(t)
	s := newTestService(t, app, DefaultPolicy())
	setUp(t, s)
	second, err := s.CreateAdmin(testCtx(t), "second-admin", password, RoleAdministrator)
	if err != nil {
		t.Fatal(err)
	}
	first, _ := heldTx(t, app, step(`UPDATE mimas.admins SET disabled_at = now() WHERE username = 'admin'`))
	// Refused at once with serialization_failure, not by waiting: a short
	// deadline turns a wait into a different error.
	quick, cancel := context.WithTimeout(testCtx(t), 5*time.Second)
	defer cancel()
	err = pgx.BeginFunc(quick, app, func(tx pgx.Tx) error {
		_, err := tx.Exec(quick, `UPDATE mimas.admins SET disabled_at = now() WHERE id = $1`, second.ID)
		return err
	})
	if code := sqlstate(err); code != "40001" {
		t.Fatalf("a second disabling while the first is open: %v (want serialization_failure at once)", err)
	}
	if err := first.Commit(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	if _, err := app.Exec(testCtx(t), `UPDATE mimas.admins SET disabled_at = now() WHERE id = $1`, second.ID); err == nil {
		t.Fatal("the last administrator was disabled after the first change committed")
	}
	var n int
	if err := app.QueryRow(testCtx(t), `SELECT count(*) FROM mimas.admins WHERE role = 'administrator' AND disabled_at IS NULL`).Scan(&n); err != nil || n != 1 {
		t.Fatalf("%d active administrators %v", n, err)
	}
}

func sqlstate(err error) string {
	var pg *pgconn.PgError
	if errors.As(err, &pg) {
		return pg.Code
	}
	return ""
}

// Second review of #43: a transaction whose snapshot is older than a
// committed change of administrators (REPEATABLE READ, SERIALIZABLE) must
// not disable or demote the last one on the strength of that old view.
// The first change has fully committed and released every lock, so only the
// snapshot is stale.
func TestAnOlderSnapshotCannotRemoveTheLastAdministrator(t *testing.T) {
	for _, level := range []pgx.TxIsoLevel{pgx.RepeatableRead, pgx.Serializable} {
		for name, change := range map[string]string{
			"disable": `UPDATE mimas.admins SET disabled_at = now() WHERE id = $1`,
			"demote":  `UPDATE mimas.admins SET role = 'read_only' WHERE id = $1`,
		} {
			t.Run(string(level)+" "+name, func(t *testing.T) {
				app, _ := migratedPools(t)
				s := newTestService(t, app, DefaultPolicy())
				setUp(t, s)
				second, err := s.CreateAdmin(testCtx(t), "second-admin", password, RoleAdministrator)
				if err != nil {
					t.Fatal(err)
				}
				old, err := app.BeginTx(testCtx(t), pgx.TxOptions{IsoLevel: level})
				if err != nil {
					t.Fatal(err)
				}
				t.Cleanup(func() { _ = old.Rollback(context.Background()) })
				var n int
				if err := old.QueryRow(testCtx(t), `SELECT count(*) FROM mimas.admins WHERE role = 'administrator' AND disabled_at IS NULL`).Scan(&n); err != nil || n != 2 {
					t.Fatalf("snapshot: %d %v", n, err)
				}
				if _, err := app.Exec(testCtx(t), `UPDATE mimas.admins SET disabled_at = now() WHERE username = 'admin'`); err != nil {
					t.Fatal(err)
				}
				_, err = old.Exec(testCtx(t), change, second.ID)
				if err == nil {
					err = old.Commit(testCtx(t))
				}
				if code := sqlstate(err); code != "40001" && code != "23514" {
					t.Fatalf("a change from an older snapshot: %v", err)
				}
				if err := app.QueryRow(testCtx(t), `SELECT count(*) FROM mimas.admins WHERE role = 'administrator' AND disabled_at IS NULL`).Scan(&n); err != nil || n != 1 {
					t.Fatalf("%d active administrators %v", n, err)
				}
			})
		}
	}
}

// The guard row is what makes an older snapshot conflict. The application
// can neither delete nor add it; if it is gone anyway (an owner's mistake),
// every change of administrators is refused instead of going unguarded.
func TestWithoutItsGuardRowNoAdministratorChangePasses(t *testing.T) {
	app, owner := migratedPools(t)
	s := newTestService(t, app, DefaultPolicy())
	setUp(t, s)
	if _, err := s.CreateAdmin(testCtx(t), "second-admin", password, RoleAdministrator); err != nil {
		t.Fatal(err)
	}
	for _, sql := range []string{`DELETE FROM mimas.admins_guard`, `TRUNCATE mimas.admins_guard`,
		`INSERT INTO mimas.admins_guard (singleton) VALUES (true) ON CONFLICT DO NOTHING`} {
		if _, err := app.Exec(testCtx(t), sql); err == nil {
			t.Errorf("application: %s", sql)
		}
	}
	if _, err := owner.Exec(testCtx(t), `DELETE FROM mimas.admins_guard`); err != nil {
		t.Fatal(err)
	}
	if _, err := app.Exec(testCtx(t), `UPDATE mimas.admins SET role = 'operator' WHERE username = 'second-admin'`); err == nil {
		t.Fatal("an administrator change passed without the guard row")
	}
}
