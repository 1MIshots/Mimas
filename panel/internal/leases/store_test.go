package leases

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/accessstate"
	"github.com/1mishots/mimas/panel/internal/db"
	"github.com/1mishots/mimas/panel/internal/dbtest"
	"github.com/1mishots/mimas/panel/internal/schema"
)

// ADR-0013, MIM-NODE-006: a lease only for an active, unexpired right of the
// node's Access State at its current version; lifetime = TTL from the
// settings, cut at the right's validity; refusals with a reason.

func testCtx(t *testing.T) context.Context {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	t.Cleanup(cancel)
	return ctx
}

func fixture(t *testing.T) *pgxpool.Pool {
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
	return pool
}

// right writes a right and updates the Access State, as the Entitlement API does.
func right(t *testing.T, pool *pgxpool.Pool, externalID, state string, version int64, validUntil *time.Time) string {
	t.Helper()
	var id string
	err := pgx.BeginFunc(testCtx(t), pool, func(tx pgx.Tx) error {
		if _, err := tx.Exec(testCtx(t), `INSERT INTO mimas.users (handle) VALUES ($1) ON CONFLICT (handle) DO NOTHING`, "u-"+externalID); err != nil {
			return err
		}
		if err := tx.QueryRow(testCtx(t), `INSERT INTO mimas.entitlements (user_id, source, integration, external_id, version, state, valid_until)
			VALUES ((SELECT id FROM mimas.users WHERE handle = $1), 'external', 'shop', $2, $3, $4, $5)
			ON CONFLICT (integration, external_id) DO UPDATE SET version = EXCLUDED.version, state = EXCLUDED.state,
			valid_until = EXCLUDED.valid_until RETURNING id`, "u-"+externalID, externalID, version, state, validUntil).Scan(&id); err != nil {
			return err
		}
		return accessstate.Changed(testCtx(t), tx, id)
	})
	if err != nil {
		t.Fatal(err)
	}
	return id
}

func node(t *testing.T, pool *pgxpool.Pool, name string) string {
	t.Helper()
	var id string
	if err := pool.QueryRow(testCtx(t), `INSERT INTO mimas.nodes (name, control_epoch) VALUES ($1, 1) RETURNING id`, name).Scan(&id); err != nil {
		t.Fatal(err)
	}
	if err := accessstate.New(pool).Ensure(testCtx(t), nil, id); err != nil {
		t.Fatal(err)
	}
	return id
}

func denials(r Reply) map[string]string {
	out := map[string]string{}
	for _, d := range r.Denied {
		out[d.EntitlementID] = d.Reason
	}
	return out
}

func TestALeaseOnlyForAnActiveRightOfTheAccessStateAtItsVersion(t *testing.T) {
	pool := fixture(t)
	n := node(t, pool, "eu-1")
	soon := time.Now().Add(10 * time.Minute)
	past := time.Now().Add(-time.Minute)
	active := right(t, pool, "active", "active", 2, nil)
	short := right(t, pool, "short", "active", 1, &soon)
	lapsed := right(t, pool, "lapsed", "active", 1, &past)
	suspended := right(t, pool, "suspended", "suspended", 1, nil)
	revoked := right(t, pool, "revoked", "revoked", 3, nil)
	var other string // a right outside the node's set: on no instance
	if err := pool.QueryRow(testCtx(t), `WITH u AS (INSERT INTO mimas.users (handle) VALUES ('u-other') RETURNING id)
		INSERT INTO mimas.entitlements (user_id, source, integration, external_id, version, state)
		SELECT id, 'external', 'shop', 'other', 1, 'active' FROM u RETURNING id`).Scan(&other); err != nil {
		t.Fatal(err)
	}
	s := New(pool, time.Hour)
	before := time.Now()
	r, err := s.Issue(testCtx(t), nil, n, accessstate.InstanceName, []Request{
		{active, 2}, {short, 1}, {lapsed, 1}, {suspended, 1}, {revoked, 3}, {other, 1},
		{"00000000-0000-4000-8000-000000000000", 1},
	})
	if err != nil {
		t.Fatal(err)
	}
	if r.Epoch != 1 || r.TTL != time.Hour.Milliseconds() || len(r.Leases) != 2 {
		t.Fatalf("reply: %+v", r)
	}
	got := map[string]Lease{}
	for _, l := range r.Leases {
		got[l.EntitlementID] = l
	}
	if l := got[active]; l.Version != 2 || l.ExpiresAt.Sub(l.IssuedAt) != time.Hour || l.IssuedAt.Before(before.Add(-time.Second)) {
		t.Fatalf("active right: %+v", l)
	}
	if l := got[short]; !l.ExpiresAt.Equal(soon.UTC().Truncate(time.Microsecond)) {
		t.Fatalf("a lease outlives its right: %+v (right ends %v)", l, soon)
	}
	want := map[string]string{lapsed: DeniedExpired, suspended: DeniedSuspended, revoked: DeniedRevoked,
		other: DeniedNotInAccessState, "00000000-0000-4000-8000-000000000000": DeniedNotInAccessState}
	d := denials(r)
	for id, reason := range want {
		if d[id] != reason {
			t.Errorf("right %s: %q, want %q", id, d[id], reason)
		}
	}
	// An older version than the right's is refused: the node must apply the
	// Access State first.
	r, err = s.Issue(testCtx(t), nil, n, accessstate.InstanceName, []Request{{active, 1}})
	if err != nil || len(r.Leases) != 0 || denials(r)[active] != DeniedStaleVersion {
		t.Fatalf("stale version: %+v %v", r, err)
	}
	var stored int
	if err := pool.QueryRow(testCtx(t), `SELECT count(*) FROM mimas.authorization_leases WHERE node_id = $1`, n).Scan(&stored); err != nil || stored != 2 {
		t.Fatalf("stored leases: %d %v", stored, err)
	}
}

// The TTL is the configured parameter, not a constant.
func TestTheLifetimeIsTheConfiguredTTL(t *testing.T) {
	pool := fixture(t)
	n := node(t, pool, "eu-1")
	r1 := right(t, pool, "a", "active", 1, nil)
	for _, ttl := range []time.Duration{time.Minute, 7 * 24 * time.Hour} {
		r, err := New(pool, ttl).Issue(testCtx(t), nil, n, accessstate.InstanceName, []Request{{r1, 1}})
		if err != nil || len(r.Leases) != 1 || r.Leases[0].ExpiresAt.Sub(r.Leases[0].IssuedAt) != ttl || r.TTL != ttl.Milliseconds() {
			t.Fatalf("ttl %v: %+v %v", ttl, r, err)
		}
	}
}

// A revocation in progress when the lease is asked for: the lease waits for
// it and is then refused.
func TestALeaseWaitsForARevocationInProgress(t *testing.T) {
	pool := fixture(t)
	n := node(t, pool, "eu-1")
	r1 := right(t, pool, "a", "active", 1, nil)
	revoke, err := pool.Begin(testCtx(t))
	if err != nil {
		t.Fatal(err)
	}
	defer revoke.Rollback(context.Background())
	if _, err := revoke.Exec(testCtx(t), `UPDATE mimas.entitlements SET state = 'revoked', version = 2 WHERE id = $1`, r1); err != nil {
		t.Fatal(err)
	}
	done := make(chan Reply, 1)
	go func() {
		r, _ := New(pool, time.Hour).Issue(context.Background(), nil, n, accessstate.InstanceName, []Request{{r1, 1}})
		done <- r
	}()
	deadline := time.Now().Add(3 * time.Second)
	for {
		var waiting bool
		if err := pool.QueryRow(testCtx(t), `SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database()
			AND wait_event_type = 'Lock' AND query LIKE '%FOR SHARE OF e%')`).Scan(&waiting); err != nil {
			t.Fatal(err)
		}
		if waiting {
			break
		}
		select {
		case r := <-done:
			t.Fatalf("the lease was answered while the revocation was in progress: %+v", r)
		default:
		}
		if time.Now().After(deadline) {
			t.Fatal("the lease did not wait for the right's row")
		}
		time.Sleep(10 * time.Millisecond)
	}
	if err := revoke.Commit(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	if r := <-done; len(r.Leases) != 0 || denials(r)[r1] != DeniedRevoked {
		t.Fatalf("lease after a committed revocation: %+v", r)
	}
}

// The right's validity ends while the lease waits for the right's row: it
// is judged after the wait.
func TestValidityIsJudgedAfterTheLockWait(t *testing.T) {
	pool := fixture(t)
	n := node(t, pool, "eu-1")
	until := time.Now().Add(600 * time.Millisecond)
	r1 := right(t, pool, "a", "active", 1, &until)
	hold, err := pool.Begin(testCtx(t))
	if err != nil {
		t.Fatal(err)
	}
	defer hold.Rollback(context.Background())
	// The row is only held, not changed: PostgreSQL does not re-check a
	// condition of the waiting statement then (Codex review of PR #27).
	if _, err := hold.Exec(testCtx(t), `SELECT 1 FROM mimas.entitlements WHERE id = $1 FOR UPDATE`, r1); err != nil {
		t.Fatal(err)
	}
	done := make(chan Reply, 1)
	go func() {
		r, _ := New(pool, time.Hour).Issue(context.Background(), nil, n, accessstate.InstanceName, []Request{{r1, 1}})
		done <- r
	}()
	time.Sleep(time.Until(until) + 300*time.Millisecond)
	if err := hold.Commit(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	if r := <-done; len(r.Leases) != 0 || denials(r)[r1] != DeniedExpired {
		t.Fatalf("a right that ended during the wait got a lease: %+v", r)
	}
}

func TestInvalidRequestsAreRefused(t *testing.T) {
	pool := fixture(t)
	n := node(t, pool, "eu-1")
	s := New(pool, time.Hour)
	for name, reqs := range map[string][]Request{
		"bad id":       {{"alice", 1}},
		"version 0":    {{"00000000-0000-4000-8000-000000000000", 0}},
		"too many":     make([]Request, MaxRequests+1),
		"uppercase id": {{"00000000-0000-4000-8000-00000000000A", 1}},
	} {
		if name == "too many" {
			for i := range reqs {
				reqs[i] = Request{"00000000-0000-4000-8000-000000000000", 1}
			}
		}
		if _, err := s.Issue(testCtx(t), nil, n, accessstate.InstanceName, reqs); !errors.Is(err, ErrInvalid) {
			t.Errorf("%s: %v", name, err)
		}
	}
}
