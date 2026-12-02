package auth

import (
	"errors"
	"fmt"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"
)

// ADR-0025: failed logins under unknown names are counted per window apart
// from the audit log, then a closed window becomes one appended record. The
// name is written neither in the log nor in the window counter (people
// type passwords into it; the lock counter keeps only a key of it). A failed
// login under a real name stays a record of its own. No record of the log is
// ever updated.

func auditCount(t *testing.T, pool *pgxpool.Pool, action string) int {
	t.Helper()
	var n int
	if err := pool.QueryRow(testCtx(t), `SELECT count(*) FROM mimas.audit_events WHERE action = $1`, action).Scan(&n); err != nil {
		t.Fatal(err)
	}
	return n
}

func windowsOf(t *testing.T, pool *pgxpool.Pool) (rows, invalid, locked int) {
	t.Helper()
	if err := pool.QueryRow(testCtx(t), `SELECT count(*), coalesce(sum(invalid_credentials), 0), coalesce(sum(locked), 0)
		FROM mimas.login_failure_windows`).Scan(&rows, &invalid, &locked); err != nil {
		t.Fatal(err)
	}
	return rows, invalid, locked
}

// policyForWindows starts a long window just before the test, so the test
// never crosses a window boundary.
func policyForWindows() Policy {
	p := DefaultPolicy()
	p.UnknownFailureWindow = 24 * time.Hour
	p.UnknownFailureOrigin = time.Now().Add(-time.Minute)
	return p
}

func TestFailuresUnderUnknownNamesBecomeOneRecordPerWindow(t *testing.T) {
	pool := migratedPool(t)
	s := newTestService(t, pool, policyForWindows())
	setUp(t, s)
	before := auditCount(t, pool, "login.failed")
	for i := range 12 {
		if _, err := s.Login(testCtx(t), fmt.Sprintf("guess-%d", i), "not the password at all"); !errors.Is(err, ErrInvalidCredentials) {
			t.Fatalf("attempt %d: %v", i, err)
		}
	}
	if got := auditCount(t, pool, "login.failed"); got != before {
		t.Fatalf("unknown names were logged one by one: %d records", got-before)
	}
	if rows, invalid, _ := windowsOf(t, pool); rows != 1 || invalid != 12 {
		t.Fatalf("windows %d, failures %d", rows, invalid)
	}
	// An open window is not written yet.
	if n, err := s.FlushUnknownFailures(testCtx(t), time.Minute); err != nil || n != 0 {
		t.Fatalf("flushed an open window: %d %v", n, err)
	}
	// Close the window (move it into the past), then flush it.
	if _, err := pool.Exec(testCtx(t), `UPDATE mimas.login_failure_windows SET window_start = window_start - interval '2 days'`); err != nil {
		t.Fatal(err)
	}
	var lastID int64
	if err := pool.QueryRow(testCtx(t), `SELECT coalesce(max(id), 0) FROM mimas.audit_events`).Scan(&lastID); err != nil {
		t.Fatal(err)
	}
	if n, err := s.FlushUnknownFailures(testCtx(t), time.Minute); err != nil || n != 1 {
		t.Fatalf("flush: %d %v", n, err)
	}
	var id int64
	var actor, outcome string
	var invalid, locked int
	var named bool
	if err := pool.QueryRow(testCtx(t), `SELECT id, actor_kind, outcome, (details->>'invalid_credentials')::int, (details->>'locked')::int,
		details::text LIKE '%guess-%' FROM mimas.audit_events WHERE action = 'login.failed.unknown'`).
		Scan(&id, &actor, &outcome, &invalid, &locked, &named); err != nil {
		t.Fatal(err)
	}
	if id <= lastID || actor != "anonymous" || invalid != 12 || locked != 0 || named {
		t.Fatalf("record id %d (after %d) actor %s invalid %d locked %d names stored %v", id, lastID, actor, invalid, locked, named)
	}
	// Flushed once: the counter is gone, a second flush writes nothing.
	if rows, _, _ := windowsOf(t, pool); rows != 0 {
		t.Fatalf("%d counter rows left", rows)
	}
	if n, err := s.FlushUnknownFailures(testCtx(t), time.Minute); err != nil || n != 0 || auditCount(t, pool, "login.failed.unknown") != 1 {
		t.Fatalf("second flush: %d %v", n, err)
	}
}

func TestAFailureUnderARealNameStaysARecordOfItsOwn(t *testing.T) {
	pool := migratedPool(t)
	s := newTestService(t, pool, policyForWindows())
	setUp(t, s)
	before := auditCount(t, pool, "login.failed")
	for range 2 {
		if _, err := s.Login(testCtx(t), "admin", "not the password at all"); !errors.Is(err, ErrInvalidCredentials) {
			t.Fatal(err)
		}
	}
	if got := auditCount(t, pool, "login.failed") - before; got != 2 {
		t.Fatalf("%d records for two failures under a real name", got)
	}
	if rows, _, _ := windowsOf(t, pool); rows != 0 {
		t.Fatal("a real name was counted as unknown")
	}
}

func TestALockedUnknownNameIsCountedAsLocked(t *testing.T) {
	pool := migratedPool(t)
	policy := policyForWindows()
	s := newTestService(t, pool, policy)
	before := auditCount(t, pool, "login.failed")
	for range policy.MaxFailures + 2 {
		_, _ = s.Login(testCtx(t), "nobody-here", "not the password at all")
	}
	_, invalid, locked := windowsOf(t, pool)
	if invalid != policy.MaxFailures || locked != 2 || auditCount(t, pool, "login.failed") != before {
		t.Fatalf("invalid %d locked %d", invalid, locked)
	}
}
