package alerts

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/audit"
	"github.com/1mishots/mimas/panel/internal/db"
	"github.com/1mishots/mimas/panel/internal/dbtest"
	"github.com/1mishots/mimas/panel/internal/schema"
)

// The "needs attention" catalog (ТЗ §10.1 alerts, ADR-0026 п. 9; A2 step
// 10г-2): one row per code and resource; a repeat counts and reopens it; an
// Administrator acknowledges exactly what was seen.

func testCtx(t *testing.T) context.Context {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	t.Cleanup(cancel)
	return ctx
}

func fixture(t *testing.T) (*Store, *pgxpool.Pool) {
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
	return New(pool), pool
}

// admin inserts an account and returns its id and a context acting as it.
func admin(t *testing.T, pool *pgxpool.Pool, name string) (string, context.Context) {
	t.Helper()
	var id string
	if err := pool.QueryRow(testCtx(t), `INSERT INTO mimas.admins (username, password_hash, role)
		VALUES ($1, 'pbkdf2-sha256$1$x$y', 'administrator') RETURNING id`, name).Scan(&id); err != nil {
		t.Fatal(err)
	}
	return id, audit.WithActor(testCtx(t), audit.Actor{Kind: audit.ActorAdmin, ID: name})
}

func raise(t *testing.T, pool *pgxpool.Pool, a Alert) {
	t.Helper()
	if err := pgx.BeginFunc(testCtx(t), pool, func(tx pgx.Tx) error { return Raise(testCtx(t), tx, a) }); err != nil {
		t.Fatal(err)
	}
}

func recovered(adminID string) Alert {
	return Alert{Code: CodeAdminRecovered, ResourceKind: "admin", ResourceID: adminID, Details: map[string]string{"username": "operator"}}
}

func only(t *testing.T, s *Store, state State) Entry {
	t.Helper()
	list, err := s.List(testCtx(t), state, "", 10)
	if err != nil {
		t.Fatal(err)
	}
	if len(list) != 1 {
		t.Fatalf("%d %s alerts, want 1: %+v", len(list), state, list)
	}
	return list[0]
}

func TestARepeatIsCountedAndAnAcknowledgementNeedsTheLatest(t *testing.T) {
	s, pool := fixture(t)
	reader, ctx := admin(t, pool, "admin")
	target, _ := admin(t, pool, "operator")
	raise(t, pool, recovered(target))
	first := only(t, s, StateOpen)
	if first.Code != CodeAdminRecovered || first.Severity != SeverityCritical || first.Occurrences != 1 ||
		first.ResourceKind != "admin" || first.ResourceID != target || first.Details["username"] != "operator" {
		t.Fatalf("first alert: %+v", first)
	}
	if first.Text.RU == "" || first.Text.EN == "" || first.Next.RU == "" || first.Next.EN == "" {
		t.Fatalf("an alert without its text: %+v", first)
	}
	raise(t, pool, recovered(target))
	second := only(t, s, StateOpen)
	if second.ID != first.ID || second.Occurrences != 2 || !second.LastSeenAt.After(first.LastSeenAt) || !second.FirstSeenAt.Equal(first.FirstSeenAt) {
		t.Fatalf("a repeat: %+v after %+v", second, first)
	}
	// Seen before the repeat: refused, the alert stays open.
	if err := s.Acknowledge(ctx, reader, first.ID, 1); !errors.Is(err, ErrChanged) {
		t.Fatalf("acknowledging an older view: %v", err)
	}
	only(t, s, StateOpen)
	if err := s.Acknowledge(ctx, reader, first.ID, 2); err != nil {
		t.Fatal(err)
	}
	seen := only(t, s, StateAcknowledged)
	if seen.AcknowledgedBy != reader || seen.AcknowledgedAt == nil {
		t.Fatalf("acknowledged: %+v", seen)
	}
	if list, err := s.List(testCtx(t), StateOpen, "", 10); err != nil || len(list) != 0 {
		t.Fatalf("open after the acknowledgement: %+v %v", list, err)
	}
	// Again: nothing changes and nothing more is audited.
	if err := s.Acknowledge(ctx, reader, first.ID, 2); err != nil {
		t.Fatal(err)
	}
	var audited int
	if err := pool.QueryRow(testCtx(t), `SELECT count(*) FROM mimas.audit_events WHERE action = 'alert.acknowledge'
		AND actor_kind = 'admin' AND actor_id = 'admin' AND target_id = $1`, first.ID).Scan(&audited); err != nil || audited != 1 {
		t.Fatalf("%d acknowledgements audited, want 1: %v", audited, err)
	}
	// A new occurrence opens it again for everyone to see.
	raise(t, pool, recovered(target))
	again := only(t, s, StateOpen)
	if again.ID != first.ID || again.Occurrences != 3 || again.AcknowledgedBy != "" || again.AcknowledgedAt != nil {
		t.Fatalf("reopened: %+v", again)
	}
}

func TestAcknowledgingAnUnknownAlertIsNotFound(t *testing.T) {
	s, pool := fixture(t)
	reader, ctx := admin(t, pool, "admin")
	for _, id := range []string{"", "not-a-uuid", "00000000-0000-4000-8000-000000000001"} {
		if err := s.Acknowledge(ctx, reader, id, 1); !errors.Is(err, ErrNotFound) {
			t.Fatalf("%q: %v", id, err)
		}
	}
	target, _ := admin(t, pool, "operator")
	raise(t, pool, recovered(target))
	id := only(t, s, StateOpen).ID
	for _, n := range []int64{0, -1} {
		if err := s.Acknowledge(ctx, reader, id, n); !errors.Is(err, ErrInvalid) {
			t.Fatalf("occurrences %d: %v", n, err)
		}
	}
}

func TestAnAlertNeverCarriesASecret(t *testing.T) {
	_, pool := fixture(t)
	target, _ := admin(t, pool, "operator")
	for _, bad := range []Alert{
		{Code: CodeAdminRecovered, ResourceKind: "admin", ResourceID: target, Details: map[string]string{"recovery_token": "x"}},
		{Code: CodeAdminRecovered, ResourceKind: "admin", ResourceID: target, Details: map[string]string{"password": "x"}},
		{Code: "no.such_code", ResourceKind: "admin", ResourceID: target},
		{Code: CodeAdminRecovered, ResourceKind: "", ResourceID: target},
		{Code: CodeAdminRecovered, ResourceKind: "admin", ResourceID: ""},
	} {
		err := pgx.BeginFunc(testCtx(t), pool, func(tx pgx.Tx) error { return Raise(testCtx(t), tx, bad) })
		if !errors.Is(err, ErrInvalid) {
			t.Fatalf("%+v: %v", bad, err)
		}
	}
}

func TestAlertsComeInPagesInTheOrderTheyAppeared(t *testing.T) {
	s, pool := fixture(t)
	var ids []string
	for i := range 5 {
		target, _ := admin(t, pool, string(rune('a'+i))+"dmin")
		raise(t, pool, recovered(target))
		ids = append(ids, target)
	}
	var got []string
	after := ""
	for {
		list, err := s.List(testCtx(t), StateOpen, after, 2)
		if err != nil {
			t.Fatal(err)
		}
		for _, e := range list {
			got = append(got, e.ResourceID)
		}
		if len(list) < 2 {
			break
		}
		after = list[len(list)-1].ID
	}
	if len(got) != 5 {
		t.Fatalf("%d alerts in pages, want 5", len(got))
	}
	for i := range ids {
		if got[i] != ids[i] {
			t.Fatalf("order %v, want %v", got, ids)
		}
	}
	for _, bad := range []string{"not-a-uuid", "00000000-0000-4000-8000-000000000001"} {
		if _, err := s.List(testCtx(t), StateOpen, bad, 2); !errors.Is(err, ErrInvalid) {
			t.Fatalf("after %q: %v", bad, err)
		}
	}
	if _, err := s.List(testCtx(t), State("closed"), "", 2); !errors.Is(err, ErrInvalid) {
		t.Fatalf("an unknown state: %v", err)
	}
}
