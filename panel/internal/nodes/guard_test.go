package nodes

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

// Codex review of PR #26 (2026-11-30): a message of a node was applied after
// its certificate's revocation had committed. Guard re-checks the
// certificate inside the transaction that changes something on the node's
// behalf, locking the certificate row so that a revocation either commits
// before the check (refused) or waits for the change (ordered before it).

func guarded(ctx context.Context, pool *pgxpool.Pool, guard func(context.Context, pgx.Tx) error) error {
	return pgx.BeginFunc(ctx, pool, func(tx pgx.Tx) error { return guard(ctx, tx) })
}

// waitForLock waits until a session of this database waits for a lock while
// running a statement that contains fragment.
func waitForLock(t *testing.T, pool *pgxpool.Pool, fragment string, done <-chan error) {
	t.Helper()
	deadline := time.Now().Add(3 * time.Second)
	for {
		select {
		case err := <-done:
			t.Fatalf("the guarded change finished before the revocation committed: %v", err)
		default:
		}
		var waiting bool
		if err := pool.QueryRow(testCtx(t), `SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database()
			AND wait_event_type = 'Lock' AND query LIKE '%' || $1 || '%')`, fragment).Scan(&waiting); err != nil {
			t.Fatal(err)
		}
		if waiting {
			return
		}
		if time.Now().After(deadline) {
			t.Fatal("the guard did not wait for the certificate row")
		}
		time.Sleep(10 * time.Millisecond)
	}
}

func TestGuardAdmitsOnlyTheCurrentCertificate(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, "eu-1")
	cert := enroll(t, s, n.ID)
	if err := guarded(testCtx(t), pool, s.Guard(cert)); err != nil {
		t.Fatalf("current certificate: %v", err)
	}
	if err := s.RevokeCertificate(testCtx(t), n.ID); err != nil {
		t.Fatal(err)
	}
	if err := guarded(testCtx(t), pool, s.Guard(cert)); !errors.Is(err, ErrUnauthorized) {
		t.Fatalf("revoked certificate: %v", err)
	}
	renewed := enroll(t, s, n.ID)
	if err := guarded(testCtx(t), pool, s.Guard(cert)); !errors.Is(err, ErrUnauthorized) {
		t.Fatalf("the previous certificate after re-enrollment: %v", err)
	}
	if err := guarded(testCtx(t), pool, s.Guard(renewed)); err != nil {
		t.Fatalf("the new certificate: %v", err)
	}
	if _, err := pool.Exec(testCtx(t), `UPDATE mimas.node_certificates SET issued_at = now() - interval '2 days', not_after = now() - interval '1 second' WHERE node_id = $1 AND revoked_at IS NULL`, n.ID); err != nil {
		t.Fatal(err)
	}
	if err := guarded(testCtx(t), pool, s.Guard(renewed)); !errors.Is(err, ErrUnauthorized) {
		t.Fatalf("expired certificate: %v", err)
	}
}

// A revocation in progress when the change starts: the guard waits for it and
// then refuses.
func TestGuardWaitsForARevocationInProgress(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, "eu-1")
	cert := enroll(t, s, n.ID)
	revoke, err := pool.Begin(testCtx(t))
	if err != nil {
		t.Fatal(err)
	}
	defer revoke.Rollback(context.Background())
	if _, err := revoke.Exec(testCtx(t), `UPDATE mimas.node_certificates SET revoked_at = now() WHERE node_id = $1 AND revoked_at IS NULL`, n.ID); err != nil {
		t.Fatal(err)
	}
	done := make(chan error, 1)
	go func() { done <- guarded(testCtx(t), pool, s.Guard(cert)) }()
	waitForLock(t, pool, "mimas.node_certificates", done)
	if err := revoke.Commit(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	if err := <-done; !errors.Is(err, ErrUnauthorized) {
		t.Fatalf("change admitted after the revocation committed: %v", err)
	}
}

// The certificate expires while the guard waits for its row: the expiry is
// judged after the wait, not at the start of the transaction.
func TestGuardJudgesExpiryAfterTheLockWait(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, "eu-1")
	cert := enroll(t, s, n.ID)
	hold, err := pool.Begin(testCtx(t))
	if err != nil {
		t.Fatal(err)
	}
	defer hold.Rollback(context.Background())
	if _, err := hold.Exec(testCtx(t), `UPDATE mimas.node_certificates SET not_after = clock_timestamp() + interval '400 milliseconds'
		WHERE node_id = $1 AND revoked_at IS NULL`, n.ID); err != nil {
		t.Fatal(err)
	}
	done := make(chan error, 1)
	go func() { done <- guarded(testCtx(t), pool, s.Guard(cert)) }()
	waitForLock(t, pool, "mimas.node_certificates", done)
	time.Sleep(700 * time.Millisecond)
	if err := hold.Commit(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	if err := <-done; !errors.Is(err, ErrUnauthorized) {
		t.Fatalf("certificate that expired during the wait admitted: %v", err)
	}
}
