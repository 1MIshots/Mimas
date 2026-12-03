package auth

import (
	"errors"
	"sync/atomic"
	"testing"
	"time"
)

func TestCodexPR43AuthenticationWaitsForConcurrentRevocation(t *testing.T) {
	for _, cookie := range []bool{false, true} {
		name := "bearer"
		if cookie {
			name = "cookie"
		}
		t.Run(name, func(t *testing.T) {
			app, _ := migratedPools(t)
			s := newTestService(t, app, DefaultPolicy())
			setUp(t, s)
			ctx := testCtx(t)
			var session Session
			var err error
			if cookie {
				session, err = s.LoginWeb(ctx, "admin", password)
			} else {
				session, err = s.Login(ctx, "admin", password)
			}
			if err != nil {
				t.Fatal(err)
			}
			tx, err := app.Begin(ctx)
			if err != nil {
				t.Fatal(err)
			}
			defer tx.Rollback(ctx)
			var pid int32
			if err := tx.QueryRow(ctx, `SELECT pg_backend_pid()`).Scan(&pid); err != nil {
				t.Fatal(err)
			}
			if _, err := tx.Exec(ctx, `UPDATE mimas.admin_sessions SET revoked_at=clock_timestamp() WHERE token_hash=$1`, digest(session.Token)); err != nil {
				t.Fatal(err)
			}
			done := make(chan error, 1)
			go func() {
				var err error
				if cookie {
					_, err = s.AuthenticateCookie(ctx, session.Token, session.CSRF, true)
				} else {
					_, err = s.Authenticate(ctx, session.Token)
				}
				done <- err
			}()
			deadline := time.Now().Add(5 * time.Second)
			for {
				var blocked bool
				if err := app.QueryRow(ctx, `SELECT EXISTS(SELECT 1 FROM pg_stat_activity WHERE $1::integer=ANY(pg_blocking_pids(pid)))`, pid).Scan(&blocked); err != nil {
					t.Fatal(err)
				}
				if blocked {
					break
				}
				if time.Now().After(deadline) {
					t.Fatal("authentication did not wait for session row")
				}
				time.Sleep(10 * time.Millisecond)
			}
			if err := tx.Commit(ctx); err != nil {
				t.Fatal(err)
			}
			select {
			case err := <-done:
				if !errors.Is(err, ErrUnauthenticated) {
					t.Fatalf("authentication returned %v after concurrent revocation committed", err)
				}
			case <-time.After(5 * time.Second):
				t.Fatal("authentication did not complete")
			}
		})
	}
}

func TestCodexPR43DatabaseConcurrentDemotions(t *testing.T) {
	app, _ := migratedPools(t)
	s := newTestService(t, app, DefaultPolicy())
	setUp(t, s)
	second, err := s.CreateAdmin(testCtx(t), "second-admin", password, RoleAdministrator)
	if err != nil {
		t.Fatal(err)
	}
	ctx := testCtx(t)
	firstTx, err := app.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer firstTx.Rollback(ctx)
	secondTx, err := app.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer secondTx.Rollback(ctx)
	if _, err := firstTx.Exec(ctx, `UPDATE mimas.admins SET role='operator' WHERE username='admin'`); err != nil {
		t.Fatal(err)
	}
	if _, err := secondTx.Exec(ctx, `UPDATE mimas.admins SET role='operator' WHERE id=$1`, second.ID); err != nil {
		t.Log("database rejected concurrent change")
		return
	}
	if err := firstTx.Commit(ctx); err != nil {
		t.Log("database rejected first commit")
		return
	}
	if err := secondTx.Commit(ctx); err != nil {
		t.Log("database rejected second commit")
		return
	}
	var n int
	if err := app.QueryRow(ctx, `SELECT count(*) FROM mimas.admins WHERE role='administrator' AND disabled_at IS NULL`).Scan(&n); err != nil {
		t.Fatal(err)
	}
	if n == 0 {
		t.Fatal("both application-role transactions committed and left zero active administrators")
	}
}

func TestCodexPR43OldPasswordLoginAfterPasswordChange(t *testing.T) {
	app, _ := migratedPools(t)
	s := newTestService(t, app, DefaultPolicy())
	setUp(t, s)
	ctx := testCtx(t)
	current, err := s.Login(ctx, "admin", password)
	if err != nil {
		t.Fatal(err)
	}
	p, err := s.Authenticate(ctx, current.Token)
	if err != nil {
		t.Fatal(err)
	}
	started, release := make(chan struct{}), make(chan struct{})
	released := false
	defer func() {
		if !released {
			close(release)
		}
	}()
	verify := s.verify
	var calls atomic.Int32
	s.verify = func(stored, input string) (bool, error) {
		if calls.Add(1) == 1 {
			close(started)
			<-release
		}
		return verify(stored, input)
	}
	type result struct {
		session Session
		err     error
	}
	done := make(chan result, 1)
	go func() { session, err := s.Login(ctx, "admin", password); done <- result{session, err} }()
	select {
	case <-started:
	case <-time.After(5 * time.Second):
		t.Fatal("login did not reach password verification")
	}
	if err := s.ChangePassword(ctx, p, password, "new password different from before"); err != nil {
		t.Fatal(err)
	}
	close(release)
	released = true
	select {
	case got := <-done:
		if got.err == nil {
			if _, err := s.Authenticate(ctx, got.session.Token); err == nil {
				t.Fatal("old-password login issued a usable session after password change committed")
			}
		}
	case <-time.After(5 * time.Second):
		t.Fatal("login did not complete")
	}
}
