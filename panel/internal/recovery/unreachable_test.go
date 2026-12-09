package recovery_test

import (
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/recovery"
)

const declarer = "0b7c1d2e-3f40-4a5b-8c6d-7e8f9a0b1c2d"

// serve gives node an engine instance named after the user, serving a new
// right with a lease until expires; it returns the right's id.
func serve(t *testing.T, owner *pgxpool.Pool, node, handle string, expires time.Time) string {
	t.Helper()
	var user, right, instance string
	ctx := testCtx(t)
	if err := owner.QueryRow(ctx, `INSERT INTO mimas.users (handle) VALUES ($1) RETURNING id::text`, handle).Scan(&user); err != nil {
		t.Fatal(err)
	}
	if err := owner.QueryRow(ctx, `INSERT INTO mimas.entitlements (user_id, source, version) VALUES ($1, 'local', 1) RETURNING id::text`,
		user).Scan(&right); err != nil {
		t.Fatal(err)
	}
	if err := owner.QueryRow(ctx, `INSERT INTO mimas.engine_instances (node_id, name) VALUES ($1, $2) RETURNING id::text`,
		node, "xray-"+handle).Scan(&instance); err != nil {
		t.Fatal(err)
	}
	for _, sql := range []string{
		`INSERT INTO mimas.access_states (engine_instance_id, seq, hash, base_seq, base_hash) VALUES ($1, 1, repeat('a', 64), 1, repeat('a', 64))`,
		`INSERT INTO mimas.access_entries (engine_instance_id, entitlement_id, entry, changed_seq) VALUES ($1, $2, '{}', 1)`,
	} {
		args := []any{instance}
		if strings.Contains(sql, "$2") {
			args = append(args, right)
		}
		if _, err := owner.Exec(ctx, sql, args...); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := owner.Exec(ctx, `INSERT INTO mimas.authorization_leases (node_id, entitlement_id, entitlement_version, control_epoch,
		issued_at, expires_at) VALUES ($1, $2, 1, 1, $3::timestamptz - interval '1 hour', $3)`, node, right, expires); err != nil {
		t.Fatal(err)
	}
	return right
}

func uncertain(t *testing.T, app *pgxpool.Pool, right string) bool {
	t.Helper()
	var u bool
	if err := app.QueryRow(testCtx(t), `SELECT coalesce((SELECT uncertain FROM mimas.quota_ledger WHERE entitlement_id = $1), false)`,
		right).Scan(&u); err != nil {
		t.Fatal(err)
	}
	return u
}

func declare(t *testing.T, app *pgxpool.Pool, node, reason string) (recovery.Declaration, error) {
	t.Helper()
	return recovery.DeclareUnreachable(testCtx(t), app, node, declarer, reason)
}

// ADR-0024 п. 7 (A2 step 9ж): in phase 2 an Administrator declares a node
// that stays silent unreachable, with a reason. Its unknown usage becomes
// uncertain on every right it serves; its leases stay valid until their
// strict term, which the declaration names; the declaration is audited and
// raised in "needs attention". It belongs to this restore.
func TestASilentNodeIsDeclaredUnreachable(t *testing.T) {
	owner, app := pools(t)
	node, other := addNode(t, owner, "eu-1"), addNode(t, owner, "eu-2")
	until := time.Date(2026, 12, 10, 12, 0, 0, 0, time.UTC)
	right := serve(t, owner, node, "alice", until)
	counted := serve(t, owner, node, "carol", until.Add(-time.Hour))
	otherRight := serve(t, owner, other, "bob", until.Add(time.Hour))
	// One right already has bytes counted: it becomes uncertain too.
	if _, err := owner.Exec(testCtx(t), `INSERT INTO mimas.quota_ledger (entitlement_id, up) VALUES ($1, 5)`, counted); err != nil {
		t.Fatal(err)
	}
	reason := "silent since the restore; the server is off"

	if _, err := declare(t, app, node, reason); !errors.Is(err, recovery.ErrNotActive) {
		t.Fatalf("outside recovery mode: %v", err)
	}
	if _, err := owner.Exec(testCtx(t), mark); err != nil {
		t.Fatal(err)
	}
	if _, err := declare(t, app, node, reason); !errors.Is(err, recovery.ErrTooEarly) {
		t.Fatalf("in phase 1: %v", err)
	}
	if _, err := owner.Exec(testCtx(t), `UPDATE mimas.recovery_mode SET phase = 2`); err != nil {
		t.Fatal(err)
	}
	for what, c := range map[string]struct{ node, reason string }{
		"no reason":   {node, " "},
		"long reason": {node, strings.Repeat("x", 501)},
		"bad id":      {"x", reason},
	} {
		if _, err := declare(t, app, c.node, c.reason); !errors.Is(err, recovery.ErrInvalid) {
			t.Errorf("%s: %v", what, err)
		}
	}
	if _, err := declare(t, app, "00000000-0000-4000-8000-000000000000", reason); !errors.Is(err, recovery.ErrNoNode) {
		t.Fatalf("no such node: %v", err)
	}

	d, err := declare(t, app, node, reason)
	if err != nil {
		t.Fatal(err)
	}
	if d.Already || d.LeasesUntil == nil || !d.LeasesUntil.Equal(until) || d.UncertainRights != 2 || d.Reason != reason || d.DeclaredBy != declarer {
		t.Fatalf("declared: %+v", d)
	}
	if !uncertain(t, app, right) || !uncertain(t, app, counted) || uncertain(t, app, otherRight) {
		t.Fatalf("uncertain: this node's rights %v %v, the other's %v", uncertain(t, app, right), uncertain(t, app, counted),
			uncertain(t, app, otherRight))
	}
	var details string
	if err := app.QueryRow(testCtx(t), `SELECT details::text FROM mimas.audit_events WHERE action = 'node.declared_unreachable'
		AND target_id = $1`, node).Scan(&details); err != nil || !strings.Contains(details, reason) {
		t.Fatalf("audit: %s %v", details, err)
	}
	var alerts int
	if err := app.QueryRow(testCtx(t), `SELECT count(*) FROM mimas.alerts WHERE code = 'node.unreachable' AND resource_kind = 'node'
		AND resource_id = $1 AND state = 'open'`, node).Scan(&alerts); err != nil || alerts != 1 {
		t.Fatalf("alerts: %d %v", alerts, err)
	}

	// Once per restore: a repeat changes nothing.
	again, err := declare(t, app, node, "another reason")
	if err != nil || !again.Already || again.Reason != reason {
		t.Fatalf("again: %+v %v", again, err)
	}
	var events int
	if err := app.QueryRow(testCtx(t), `SELECT count(*) FROM mimas.audit_events WHERE action = 'node.declared_unreachable'`).
		Scan(&events); err != nil || events != 1 {
		t.Fatalf("%d declaration events %v", events, err)
	}

	r := report(t, app)
	got := nodeIn(t, r, node).Unreachable
	if got == nil || got.Reason != reason || got.LeasesUntil == nil || !got.LeasesUntil.Equal(until) {
		t.Fatalf("the report: %+v", got)
	}
	if nodeIn(t, r, other).Unreachable != nil {
		t.Fatal("the other node is reported unreachable")
	}
	// Another restore starts again.
	if _, err := owner.Exec(testCtx(t), `UPDATE mimas.recovery_mode SET restore_id = gen_random_uuid()`); err != nil {
		t.Fatal(err)
	}
	if nodeIn(t, report(t, app), node).Unreachable != nil {
		t.Fatal("a declaration of another restore is reported")
	}
	// The database refuses a blank reason too.
	if _, err := app.Exec(testCtx(t), `INSERT INTO mimas.unreachable_nodes (restore_id, node_id, reason, declared_by, uncertain_rights)
		SELECT restore_id, $1, ' ', $2, 0 FROM mimas.recovery_mode`, node, declarer); err == nil {
		t.Fatal("a blank reason is stored")
	}
}

// A node without leases has no strict term to wait for.
func TestANodeWithoutLeasesIsDeclaredWithoutATerm(t *testing.T) {
	owner, app := pools(t)
	node := addNode(t, owner, "eu-1")
	if _, err := owner.Exec(testCtx(t), mark); err != nil {
		t.Fatal(err)
	}
	if _, err := owner.Exec(testCtx(t), `UPDATE mimas.recovery_mode SET phase = 2`); err != nil {
		t.Fatal(err)
	}
	d, err := declare(t, app, node, "never came back")
	if err != nil || d.LeasesUntil != nil || d.UncertainRights != 0 {
		t.Fatalf("declared: %+v %v", d, err)
	}
	if u := nodeIn(t, report(t, app), node).Unreachable; u == nil || u.LeasesUntil != nil || u.UncertainRights != 0 {
		t.Fatalf("the report: %+v", u)
	}
}
