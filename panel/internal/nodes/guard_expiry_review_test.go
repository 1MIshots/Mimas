package nodes

// Regression test from the Codex review of PR #27 (2026-11-30), moved here
// unchanged except for formatting.

import (
    "context"
    "errors"
    "testing"
    "time"
)

// A row lock without an UPDATE is enough to expose a WHERE time check
// evaluated before waiting; the row's expiry passes while Guard waits.
func TestReviewGuardRefusesCertificateExpiredDuringLockWait(t *testing.T) {
    s, pool := fixture(t)
    ctx := testCtx(t)
    n := node(t, s, "review-guard-expiry")
    cert := enroll(t, s, n.ID)
    if _, err := pool.Exec(ctx, `UPDATE mimas.node_certificates SET not_after = clock_timestamp() + interval '3 seconds' WHERE node_id = $1`, n.ID); err != nil { t.Fatal(err) }
    blocker, err := pool.Begin(ctx)
    if err != nil { t.Fatal(err) }
    defer blocker.Rollback(context.Background())
    if _, err := blocker.Exec(ctx, `SELECT id FROM mimas.node_certificates WHERE node_id = $1 FOR UPDATE`, n.ID); err != nil { t.Fatal(err) }
    done := make(chan error, 1)
    go func() { done <- s.HeartbeatAs(ctx, s.Guard(cert), n.ID, "expired-review", 1) }()
    deadline := time.Now().Add(2 * time.Second)
    for {
        var waiting bool
        if err := pool.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock' AND query LIKE '%mimas.node_certificates%')`).Scan(&waiting); err != nil { t.Fatal(err) }
        if waiting { break }
        if time.Now().After(deadline) { t.Fatal("Guard did not reach the certificate lock wait") }
        time.Sleep(10 * time.Millisecond)
    }
    for {
        var expired bool
        if err := pool.QueryRow(ctx, `SELECT clock_timestamp() > not_after FROM mimas.node_certificates WHERE node_id = $1`, n.ID).Scan(&expired); err != nil { t.Fatal(err) }
        if expired { break }
        time.Sleep(10 * time.Millisecond)
    }
    if err := blocker.Rollback(ctx); err != nil { t.Fatal(err) }
    if err := <-done; !errors.Is(err, ErrUnauthorized) { t.Fatalf("an expired certificate was allowed to update heartbeat after a lock wait: %v", err) }
}
