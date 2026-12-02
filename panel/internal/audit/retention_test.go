package audit

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

// ADR-0025 (owner 2026-12-02): records older than the retention — a year by
// default, never under 90 days — are removed only by the owner's function,
// a batch at a time, each batch leaving a record of what it removed.

func backdated(t *testing.T, pool *pgxpool.Pool, target string, days int) {
	t.Helper()
	if _, err := pool.Exec(testCtx(t), `INSERT INTO mimas.audit_events (occurred_at, actor_kind, action, target_id)
		VALUES (now() - make_interval(days => $1), 'system', 'test.old', $2)`, days, target); err != nil {
		t.Fatal(err)
	}
}

func remaining(t *testing.T, pool *pgxpool.Pool) string {
	t.Helper()
	var ids string
	if err := pool.QueryRow(testCtx(t), `SELECT coalesce(string_agg(target_id, ',' ORDER BY id), '') FROM mimas.audit_events
		WHERE action = 'test.old'`).Scan(&ids); err != nil {
		t.Fatal(err)
	}
	return ids
}

func purges(t *testing.T, pool *pgxpool.Pool) []int64 {
	t.Helper()
	rows, err := pool.Query(testCtx(t), `SELECT (details->>'removed')::bigint FROM mimas.audit_events
		WHERE action = 'audit.purge' AND actor_kind = 'system' ORDER BY id`)
	if err != nil {
		t.Fatal(err)
	}
	defer rows.Close()
	var out []int64
	for rows.Next() {
		var n int64
		if err := rows.Scan(&n); err != nil {
			t.Fatal(err)
		}
		out = append(out, n)
	}
	return out
}

func TestPurgeRemovesOnlyRecordsOlderThanTheRetention(t *testing.T) {
	_, pool := fixture(t)
	for _, r := range []struct {
		id   string
		days int
	}{{"d400", 400}, {"d370", 370}, {"d200", 200}, {"d100", 100}, {"d80", 80}, {"d0", 0}} {
		backdated(t, pool, r.id, r.days)
	}
	removed, err := Purge(testCtx(t), pool, 365, 1)
	if err != nil || removed != 2 {
		t.Fatalf("a year: removed %d, %v", removed, err)
	}
	if got := remaining(t, pool); got != "d200,d100,d80,d0" {
		t.Fatalf("after a year's purge: %s", got)
	}
	// Batches of one: each removal is recorded with what it removed.
	if got := purges(t, pool); len(got) != 2 || got[0] != 1 || got[1] != 1 {
		t.Fatalf("purge records: %v", got)
	}
	removed, err = Purge(testCtx(t), pool, 90, 1000)
	if err != nil || removed != 2 {
		t.Fatalf("90 days: removed %d, %v", removed, err)
	}
	if got := remaining(t, pool); got != "d80,d0" {
		t.Fatalf("after the minimum: %s", got)
	}
	// Nothing left to remove: no empty records either.
	if removed, err := Purge(testCtx(t), pool, 90, 1000); err != nil || removed != 0 || len(purges(t, pool)) != 3 {
		t.Fatalf("idle purge: %d %v %v", removed, err, purges(t, pool))
	}
}

func TestThePurgeNeverGoesUnderNinetyDays(t *testing.T) {
	_, pool, owner := fixtureWithOwner(t)
	backdated(t, pool, "d80", 80)
	backdated(t, pool, "d1", 1)
	if _, err := Purge(testCtx(t), pool, 89, 1000); err == nil {
		t.Fatal("a retention under 90 days was accepted")
	}
	// Asked directly for "everything up to now", the function still keeps
	// the last 90 days.
	var removed int64
	if err := pool.QueryRow(testCtx(t), `SELECT mimas.audit_purge(now() + interval '1 day', 1000)`).Scan(&removed); err != nil || removed != 0 {
		t.Fatalf("removed %d, %v", removed, err)
	}
	// Even the owner, with the purge switch on, cannot delete a young record.
	if _, err := owner.Exec(testCtx(t), `SELECT set_config('mimas.audit_purge', 'on', false);
		DELETE FROM mimas.audit_events WHERE target_id = 'd80'`); err == nil || !strings.Contains(err.Error(), "append-only") {
		t.Fatalf("owner deleted a young record: %v", err)
	}
	for _, q := range []string{`SELECT mimas.audit_purge(NULL, 10)`, `SELECT mimas.audit_purge(now(), 0)`, `SELECT mimas.audit_purge(now(), 10001)`} {
		if _, err := pool.Exec(testCtx(t), q); err == nil {
			t.Errorf("%s: accepted", q)
		}
	}
	if got := remaining(t, pool); got != "d80,d1" {
		t.Fatalf("records lost: %s", got)
	}
}

func TestOnlyTheFunctionMayRemoveOldRecords(t *testing.T) {
	_, pool, owner := fixtureWithOwner(t)
	backdated(t, pool, "d400", 400)
	// The application role with the purge switch on: its own DELETE is not
	// allowed at all (no privilege), so the switch gives it nothing.
	if _, err := pool.Exec(testCtx(t), `SELECT set_config('mimas.audit_purge', 'on', false);
		DELETE FROM mimas.audit_events WHERE target_id = 'd400'`); err == nil {
		t.Fatal("the application role deleted a record itself")
	}
	// The owner without the switch: the trigger refuses even an old record.
	if _, err := owner.Exec(testCtx(t), `DELETE FROM mimas.audit_events WHERE target_id = 'd400'`); err == nil ||
		!strings.Contains(err.Error(), "append-only") {
		t.Fatalf("the owner deleted without the purge switch: %v", err)
	}
	// A role given DELETE by mistake, with the switch on, is still not the
	// owner: the trigger refuses it.
	var app string
	if err := pool.QueryRow(testCtx(t), `SELECT current_user`).Scan(&app); err != nil {
		t.Fatal(err)
	}
	if _, err := owner.Exec(testCtx(t), `GRANT DELETE ON mimas.audit_events TO `+pgx.Identifier{app}.Sanitize()); err != nil {
		t.Fatal(err)
	}
	if _, err := pool.Exec(testCtx(t), `SELECT set_config('mimas.audit_purge', 'on', false);
		DELETE FROM mimas.audit_events WHERE target_id = 'd400'`); err == nil || !strings.Contains(err.Error(), "append-only") {
		t.Fatalf("a non-owner with DELETE removed a record: %v", err)
	}
	if got := remaining(t, pool); got != "d400" {
		t.Fatalf("record lost: %s", got)
	}
}

// A purge's own record takes the same order lock as every record, so a
// reader paging by id never passes a record that commits later.
func TestPurgeKeepsTheRecordOrder(t *testing.T) {
	_, pool := fixture(t)
	backdated(t, pool, "d400", 400)
	open, err := pool.Begin(testCtx(t))
	if err != nil {
		t.Fatal(err)
	}
	defer open.Rollback(context.Background())
	if err := Record(testCtx(t), open, Event{Action: "node.create", TargetID: "open"}); err != nil {
		t.Fatal(err)
	}
	done := make(chan error, 1)
	go func() {
		_, err := Purge(context.Background(), pool, 365, 1000)
		done <- err
	}()
	deadline := time.Now().Add(10 * time.Second)
	for {
		var waiting bool
		if err := pool.QueryRow(testCtx(t), `SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database()
			AND wait_event_type = 'Lock' AND query LIKE '%audit_purge%')`).Scan(&waiting); err != nil {
			t.Fatal(err)
		}
		if waiting {
			break
		}
		select {
		case err := <-done:
			t.Fatalf("the purge wrote its record while another record was open: %v", err)
		default:
		}
		if time.Now().After(deadline) {
			t.Fatal("the purge neither waited nor finished")
		}
		time.Sleep(20 * time.Millisecond)
	}
	if err := open.Commit(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	var openID, purgeID int64
	if err := pool.QueryRow(testCtx(t), `SELECT (SELECT id FROM mimas.audit_events WHERE target_id = 'open'),
		(SELECT id FROM mimas.audit_events WHERE action = 'audit.purge')`).Scan(&openID, &purgeID); err != nil || purgeID <= openID {
		t.Fatalf("open record %d, purge record %d, %v", openID, purgeID, err)
	}
}
