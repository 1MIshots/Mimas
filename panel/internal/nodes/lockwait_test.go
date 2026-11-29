package nodes

import (
	"context"
	"errors"
	"testing"
	"time"
)

// Codex review of PR #24 (2026-11-29): now() inside a transaction is the
// time the transaction started, so a token that expired while enrollment
// waited for its row lock was still accepted. The token is valid when the
// transaction starts, expires while another transaction holds its row, and
// must then be refused without recording a certificate.
func TestEnrollmentRefusesATokenThatExpiredDuringALockWait(t *testing.T) {
	s, pool := fixture(t)
	ctx := testCtx(t)
	n := node(t, s, "review-lock-expiry")
	tok := token(t, s, n.ID)
	if _, err := pool.Exec(ctx, `UPDATE mimas.node_enrollment_tokens SET expires_at = clock_timestamp() + interval '3 seconds' WHERE token_hash = $1`, digest(tok)); err != nil {
		t.Fatal(err)
	}
	blocker, err := pool.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer blocker.Rollback(context.Background())
	if _, err := blocker.Exec(ctx, `SELECT id FROM mimas.node_enrollment_tokens WHERE token_hash = $1 FOR UPDATE`, digest(tok)); err != nil {
		t.Fatal(err)
	}
	csr := newCSR(t)
	done := make(chan error, 1)
	go func() { _, err := s.Enroll(ctx, tok, csr); done <- err }()
	deadline := time.Now().Add(2 * time.Second)
	for {
		var waiting bool
		if err := pool.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock' AND query LIKE '%mimas.node_enrollment_tokens%')`).Scan(&waiting); err != nil {
			t.Fatal(err)
		}
		if waiting {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("enrollment did not reach the expected lock wait")
		}
		time.Sleep(20 * time.Millisecond)
	}
	deadline = time.Now().Add(4 * time.Second)
	for {
		var expired bool
		if err := pool.QueryRow(ctx, `SELECT clock_timestamp() > expires_at FROM mimas.node_enrollment_tokens WHERE token_hash = $1`, digest(tok)).Scan(&expired); err != nil {
			t.Fatal(err)
		}
		if expired {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("synthetic token did not expire")
		}
		time.Sleep(20 * time.Millisecond)
	}
	if err := blocker.Rollback(ctx); err != nil {
		t.Fatal(err)
	}
	err = <-done
	if !errors.Is(err, ErrInvalidToken) {
		t.Fatalf("expired enrollment token was accepted after waiting for a row lock: %v", err)
	}
	if count(t, pool, `SELECT count(*) FROM mimas.node_certificates`) != 0 {
		t.Fatal("a certificate was recorded for a token that expired during the lock wait")
	}
	if count(t, pool, `SELECT count(*) FROM mimas.node_enrollment_tokens WHERE used_at IS NOT NULL`) != 0 {
		t.Fatal("the expired token was marked as used")
	}
}
