package audit

import (
	"context"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/db"
	"github.com/1mishots/mimas/panel/internal/dbtest"
	"github.com/1mishots/mimas/panel/internal/schema"
)

// MIM-SEC-004: records in the transaction of the change, actor from the
// request, no secrets, append-only, read in id order without skipping a
// record that commits later.

func testCtx(t *testing.T) context.Context {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	t.Cleanup(cancel)
	return ctx
}

func fixture(t *testing.T) (*Store, *pgxpool.Pool) {
	t.Helper()
	s, app, _ := fixtureWithOwner(t)
	return s, app
}

// fixtureWithOwner also returns a pool of the schema owner (ADR-0025), for
// tests that change the schema or check what only the triggers stop.
func fixtureWithOwner(t *testing.T) (*Store, *pgxpool.Pool, *pgxpool.Pool) {
	t.Helper()
	database := dbtest.Fresh(t)
	if _, err := schema.Migrate(testCtx(t), database.OwnerURL); err != nil {
		t.Fatal(err)
	}
	var pools []*pgxpool.Pool
	for _, url := range []string{database.AppURL, database.OwnerURL} {
		pool, err := db.Open(testCtx(t), url)
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(pool.Close)
		pools = append(pools, pool)
	}
	return New(pools[0]), pools[0], pools[1]
}

func TestRecordsCarryTheActorAndComeInPages(t *testing.T) {
	s, pool := fixture(t)
	admin := WithActor(testCtx(t), Actor{Kind: ActorAdmin, ID: "admin"})
	for i := range 5 {
		if err := RecordAlone(admin, pool, Event{Action: "node.create", TargetKind: "node", TargetID: string(rune('a' + i)),
			Details: map[string]any{"name": "eu"}}); err != nil {
			t.Fatal(err)
		}
	}
	node := Actor{Kind: ActorNode, ID: "n1"}
	if err := RecordAlone(testCtx(t), pool, Event{Action: "node.enroll", Actor: &node}); err != nil {
		t.Fatal(err)
	}
	if err := RecordAlone(testCtx(t), pool, Event{Action: "setup_token.create"}); err != nil {
		t.Fatal(err)
	}
	first, err := s.List(testCtx(t), Filter{}, 0, 3)
	if err != nil || len(first) != 3 || first[0].Actor != (Actor{Kind: ActorAdmin, ID: "admin"}) || first[0].TargetID != "a" {
		t.Fatalf("first page: %+v %v", first, err)
	}
	rest, err := s.List(testCtx(t), Filter{}, first[2].ID, 10)
	if err != nil || len(rest) != 4 || rest[3].Actor.Kind != ActorSystem || rest[2].Actor != node {
		t.Fatalf("rest: %+v %v", rest, err)
	}
	only, err := s.List(testCtx(t), Filter{Action: "node.enroll"}, 0, 10)
	if err != nil || len(only) != 1 {
		t.Fatalf("by action: %+v %v", only, err)
	}
	byTarget, err := s.List(testCtx(t), Filter{TargetID: "c"}, 0, 10)
	if err != nil || len(byTarget) != 1 || string(byTarget[0].Details) != `{"name": "eu"}` {
		t.Fatalf("by target: %+v %v", byTarget, err)
	}
}

func TestDetailsThatNameASecretAreRefused(t *testing.T) {
	_, pool := fixture(t)
	for _, key := range []string{"password", "api_token", "Setup_Token", "secret", "csr", "private_key", "payload", "token_hash", "key"} {
		if err := RecordAlone(testCtx(t), pool, Event{Action: "node.create", Details: map[string]any{key: "x"}}); !errors.Is(err, ErrInvalid) {
			t.Errorf("detail %q: %v", key, err)
		}
	}
	for _, action := range []string{"", "create", "Node.Create", "node..create", strings.Repeat("a.", 40) + "a"} {
		if err := RecordAlone(testCtx(t), pool, Event{Action: action}); !errors.Is(err, ErrInvalid) {
			t.Errorf("action %q: %v", action, err)
		}
	}
	var n int
	if err := pool.QueryRow(testCtx(t), `SELECT count(*) FROM mimas.audit_events`).Scan(&n); err != nil || n != 0 {
		t.Fatalf("refused records were written: %d %v", n, err)
	}
}

// The application role may not change the log at all (its rights,
// ADR-0025); even the owner of the table is stopped by the triggers.
func TestTheLogOnlyGrows(t *testing.T) {
	_, pool, owner := fixtureWithOwner(t)
	if err := RecordAlone(testCtx(t), pool, Event{Action: "node.create"}); err != nil {
		t.Fatal(err)
	}
	for _, q := range []string{
		`UPDATE mimas.audit_events SET action = 'node.delete'`,
		`DELETE FROM mimas.audit_events`,
		`TRUNCATE mimas.audit_events`,
	} {
		if _, err := pool.Exec(testCtx(t), q); err == nil || !strings.Contains(err.Error(), "permission denied") {
			t.Errorf("application role, %s: %v", q, err)
		}
		if _, err := owner.Exec(testCtx(t), q); err == nil || !strings.Contains(err.Error(), "append-only") {
			t.Errorf("owner, %s: %v", q, err)
		}
	}
	var n int
	if err := pool.QueryRow(testCtx(t), `SELECT count(*) FROM mimas.audit_events WHERE action = 'node.create'`).Scan(&n); err != nil || n != 1 {
		t.Fatalf("the record changed: %d %v", n, err)
	}
}

// A record taken in a transaction that commits later must not be passed by
// a reader paging by id: the second record waits for the first to commit.
func TestRecordsCommitInIDOrder(t *testing.T) {
	s, pool := fixture(t)
	first, err := pool.Begin(testCtx(t))
	if err != nil {
		t.Fatal(err)
	}
	defer first.Rollback(context.Background())
	if err := Record(testCtx(t), first, Event{Action: "node.create", TargetID: "first"}); err != nil {
		t.Fatal(err)
	}
	done := make(chan error, 1)
	go func() {
		done <- RecordAlone(context.Background(), pool, Event{Action: "node.create", TargetID: "second"})
	}()
	deadline := time.Now().Add(3 * time.Second)
	for {
		select {
		case err := <-done:
			t.Fatalf("a later record committed before an earlier one: %v", err)
		default:
		}
		var waiting bool
		if err := pool.QueryRow(testCtx(t), `SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database()
			AND wait_event_type = 'Lock')`).Scan(&waiting); err != nil {
			t.Fatal(err)
		}
		if waiting {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("the second record did not wait")
		}
		time.Sleep(10 * time.Millisecond)
	}
	// A reader now sees nothing it could later skip.
	if seen, err := s.List(testCtx(t), Filter{}, 0, 10); err != nil || len(seen) != 0 {
		t.Fatalf("visible while the first is open: %+v %v", seen, err)
	}
	if err := first.Commit(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	all, err := s.List(testCtx(t), Filter{}, 0, 10)
	if err != nil || len(all) != 2 || all[0].TargetID != "first" || all[1].TargetID != "second" {
		t.Fatalf("order: %+v %v", all, err)
	}
}
