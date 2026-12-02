package schema

import (
	"context"
	"errors"
	"strings"
	"testing"

	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/db"
	"github.com/1mishots/mimas/panel/internal/dbtest"
)

// MIM-DATA-001: schema, migrations and the User/Entitlement/Subscription
// relations (ADR-0011, §7.1).

func migrated(t *testing.T) *pgxpool.Pool {
	t.Helper()
	database := dbtest.Fresh(t)
	if _, err := Migrate(ctx(t), database.OwnerURL); err != nil {
		t.Fatal(err)
	}
	pool, err := db.Open(ctx(t), database.AppURL)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(pool.Close)
	return pool
}

func code(err error) string {
	var pg *pgconn.PgError
	if errors.As(err, &pg) {
		return pg.Code
	}
	return ""
}

const (
	foreignKeyViolation = "23503"
	restrictViolation   = "23001" // ON DELETE RESTRICT
	uniqueViolation     = "23505"
	checkViolation      = "23514"
	notNullViolation    = "23502"
)

func user(t *testing.T, pool *pgxpool.Pool, handle string) string {
	t.Helper()
	var id string
	if err := pool.QueryRow(ctx(t), `INSERT INTO mimas.users (handle) VALUES ($1) RETURNING id`, handle).Scan(&id); err != nil {
		t.Fatal(err)
	}
	return id
}

func entitlement(t *testing.T, pool *pgxpool.Pool, userID string) string {
	t.Helper()
	var id string
	if err := pool.QueryRow(ctx(t), `INSERT INTO mimas.entitlements (user_id, source, version) VALUES ($1, 'local', 1)
		RETURNING id`, userID).Scan(&id); err != nil {
		t.Fatal(err)
	}
	return id
}

func subscribe(c context.Context, pool *pgxpool.Pool, userID, entitlementID string) error {
	_, err := pool.Exec(c, `INSERT INTO mimas.subscriptions (user_id, entitlement_id) VALUES ($1, $2)`, userID, entitlementID)
	return err
}

func TestUserEntitlementSubscriptionChain(t *testing.T) {
	pool := migrated(t)
	alice := user(t, pool, "alice")
	right := entitlement(t, pool, alice)
	for range 2 { // several subscriptions may share one entitlement (§7.1)
		if err := subscribe(ctx(t), pool, alice, right); err != nil {
			t.Fatal(err)
		}
	}
	var handle string
	var subscriptions int
	err := pool.QueryRow(ctx(t), `SELECT u.handle, count(s.id) FROM mimas.users u
		JOIN mimas.entitlements e ON e.user_id = u.id
		JOIN mimas.subscriptions s ON s.entitlement_id = e.id AND s.user_id = u.id
		WHERE u.id = $1 GROUP BY u.handle`, alice).Scan(&handle, &subscriptions)
	if err != nil || handle != "alice" || subscriptions != 2 {
		t.Fatalf("chain = %s %d, %v", handle, subscriptions, err)
	}
}

func TestSubscriptionCannotUseAnotherUsersEntitlement(t *testing.T) {
	pool := migrated(t)
	alice, bob := user(t, pool, "alice"), user(t, pool, "bob")
	bobsRight := entitlement(t, pool, bob)
	if err := subscribe(ctx(t), pool, alice, bobsRight); code(err) != foreignKeyViolation {
		t.Fatalf("subscription on another user's entitlement = %v", err)
	}
}

func TestReferencesMustExistAndHistoryIsNotDeletedImplicitly(t *testing.T) {
	pool := migrated(t)
	ghost := "00000000-0000-0000-0000-000000000001"
	if _, err := pool.Exec(ctx(t), `INSERT INTO mimas.entitlements (user_id, source, version) VALUES ($1, 'local', 1)`,
		ghost); code(err) != foreignKeyViolation {
		t.Fatalf("entitlement for a missing user = %v", err)
	}
	alice := user(t, pool, "alice")
	right := entitlement(t, pool, alice)
	if err := subscribe(ctx(t), pool, alice, right); err != nil {
		t.Fatal(err)
	}
	if _, err := pool.Exec(ctx(t), `DELETE FROM mimas.entitlements WHERE id = $1`, right); code(err) != restrictViolation {
		t.Fatalf("entitlement with subscriptions deleted: %v", err)
	}
	if _, err := pool.Exec(ctx(t), `DELETE FROM mimas.users WHERE id = $1`, alice); code(err) != restrictViolation {
		t.Fatalf("user with rights deleted: %v", err)
	}
	bob := user(t, pool, "bob") // a right alone, without subscriptions, also keeps its user
	entitlement(t, pool, bob)
	if _, err := pool.Exec(ctx(t), `DELETE FROM mimas.users WHERE id = $1`, bob); code(err) != restrictViolation {
		t.Fatalf("user with a right but no subscription deleted: %v", err)
	}
}

func TestEntitlementSourceIdentityAndVersionRules(t *testing.T) {
	pool := migrated(t)
	alice := user(t, pool, "alice")
	cases := []struct {
		name string
		sql  string
		args []any
		code string
	}{
		{"external without external id", `INSERT INTO mimas.entitlements (user_id, source, integration, version) VALUES ($1, 'external', 'billing', 1)`, []any{alice}, checkViolation},
		{"external without integration", `INSERT INTO mimas.entitlements (user_id, source, external_id, version) VALUES ($1, 'external', 'e-1', 1)`, []any{alice}, checkViolation},
		{"local with external id", `INSERT INTO mimas.entitlements (user_id, source, integration, external_id, version) VALUES ($1, 'local', 'billing', 'e-1', 1)`, []any{alice}, checkViolation},
		{"unknown source", `INSERT INTO mimas.entitlements (user_id, source, version) VALUES ($1, 'other', 1)`, []any{alice}, checkViolation},
		{"zero version", `INSERT INTO mimas.entitlements (user_id, source, version) VALUES ($1, 'local', 0)`, []any{alice}, checkViolation},
		{"negative quota", `INSERT INTO mimas.entitlements (user_id, source, version, quota_bytes) VALUES ($1, 'local', 1, -1)`, []any{alice}, checkViolation},
		{"unknown state", `INSERT INTO mimas.entitlements (user_id, source, version, state) VALUES ($1, 'local', 1, 'paused')`, []any{alice}, checkViolation},
		{"missing version", `INSERT INTO mimas.entitlements (user_id, source) VALUES ($1, 'local')`, []any{alice}, notNullViolation},
	}
	for _, c := range cases {
		if _, err := pool.Exec(ctx(t), c.sql, c.args...); code(err) != c.code {
			t.Errorf("%s: %v (want SQLSTATE %s)", c.name, err, c.code)
		}
	}
	first := `INSERT INTO mimas.entitlements (user_id, source, integration, external_id, version) VALUES ($1, 'external', 'billing', 'e-1', 1)`
	if _, err := pool.Exec(ctx(t), first, alice); err != nil {
		t.Fatal(err)
	}
	if _, err := pool.Exec(ctx(t), first, alice); code(err) != uniqueViolation {
		t.Fatalf("duplicate external id within one integration = %v", err)
	}
	if _, err := pool.Exec(ctx(t), `INSERT INTO mimas.entitlements (user_id, source, integration, external_id, version)
		VALUES ($1, 'external', 'other-billing', 'e-1', 1)`, alice); err != nil {
		t.Fatalf("same external id in another integration: %v", err)
	}
}

func TestUserHandlesAreUniqueAndNormalized(t *testing.T) {
	pool := migrated(t)
	user(t, pool, "alice")
	if _, err := pool.Exec(ctx(t), `INSERT INTO mimas.users (handle) VALUES ('alice')`); code(err) != uniqueViolation {
		t.Fatalf("duplicate handle = %v", err)
	}
	for _, bad := range []string{"", "Alice", "-alice", "al ice", "a/b", strings.Repeat("a", 65)} {
		if _, err := pool.Exec(ctx(t), `INSERT INTO mimas.users (handle) VALUES ($1)`, bad); code(err) != checkViolation {
			t.Errorf("handle %q: %v", bad, err)
		}
	}
}

func TestSubscriptionRevocationIsConsistentAndKeepsTheRow(t *testing.T) {
	pool := migrated(t)
	alice := user(t, pool, "alice")
	right := entitlement(t, pool, alice)
	var id string
	if err := pool.QueryRow(ctx(t), `INSERT INTO mimas.subscriptions (user_id, entitlement_id) VALUES ($1, $2) RETURNING id`,
		alice, right).Scan(&id); err != nil {
		t.Fatal(err)
	}
	if _, err := pool.Exec(ctx(t), `UPDATE mimas.subscriptions SET state = 'revoked' WHERE id = $1`, id); code(err) != checkViolation {
		t.Fatalf("revoked without revoked_at = %v", err)
	}
	if _, err := pool.Exec(ctx(t), `UPDATE mimas.subscriptions SET revoked_at = now() WHERE id = $1`, id); code(err) != checkViolation {
		t.Fatalf("revoked_at on an active subscription = %v", err)
	}
	if _, err := pool.Exec(ctx(t), `UPDATE mimas.subscriptions SET state = 'revoked', revoked_at = now() WHERE id = $1`, id); err != nil {
		t.Fatal(err)
	}
	var users, rights int
	if err := pool.QueryRow(ctx(t), `SELECT (SELECT count(*) FROM mimas.users), (SELECT count(*) FROM mimas.entitlements)`).
		Scan(&users, &rights); err != nil || users != 1 || rights != 1 {
		t.Fatalf("revoking a subscription changed users/rights: %d %d %v", users, rights, err)
	}
}
