package schema

import (
	"errors"
	"testing"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/db"
	"github.com/1mishots/mimas/panel/internal/dbtest"
)

// ADR-0025: `migrate` runs as the owner of the schema, `serve` as the
// application role. The application role gets data rights only, the audit
// log only grows, and nothing it can do — or be granted through another
// role — gives it the owner's powers. Checked with real PostgreSQL rights,
// not with the panel's code.

func withRoles(t *testing.T) dbtest.Database {
	t.Helper()
	d := dbtest.Fresh(t)
	if _, err := Migrate(ctx(t), d.OwnerURL); err != nil {
		t.Fatal(err)
	}
	return d
}

func openAs(t *testing.T, url string) *pgxpool.Pool {
	t.Helper()
	pool, err := db.Open(ctx(t), url)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(pool.Close)
	return pool
}

func TestTheApplicationRoleHasDataRightsOnly(t *testing.T) {
	d := withRoles(t)
	app := openAs(t, d.AppURL)
	rows, err := app.Query(ctx(t), `SELECT c.relname,
		has_table_privilege(c.oid, 'SELECT'), has_table_privilege(c.oid, 'INSERT'),
		has_table_privilege(c.oid, 'UPDATE'), has_table_privilege(c.oid, 'DELETE'),
		has_table_privilege(c.oid, 'TRUNCATE'), has_table_privilege(c.oid, 'REFERENCES'),
		has_table_privilege(c.oid, 'TRIGGER')
		FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
		WHERE n.nspname = 'mimas' AND c.relkind IN ('r', 'p') ORDER BY c.relname`)
	if err != nil {
		t.Fatal(err)
	}
	tables := 0
	for rows.Next() {
		var name string
		var sel, ins, upd, del, trunc, ref, trig bool
		if err := rows.Scan(&name, &sel, &ins, &upd, &del, &trunc, &ref, &trig); err != nil {
			t.Fatal(err)
		}
		tables++
		// ADR-0024 п. 7, 7а: a reconciliation mark and a declaration that a
		// node is unreachable are only added.
		appendOnly := name == "audit_events" || name == "reconciled_rights" || name == "reconciliation_completions" ||
			name == "unreachable_nodes"
		keyTable := name == "encryption_keys" || name == "keyring_control"
		marker := name == "login_throttle_legacy" || name == "admins_guard" || name == "backup_telegram_key_state" || name == "backup_telegram_metadata" // ADR-0028/0023/0029: read and update only
		readOnly := name == "recovery_mode" || name == "installation" || name == "epoch_advances"                                                        // ADR-0024: only restore, as the owner, sets the mark and the restore_id; only the owner's function accepts an advance
		if !sel || ins == (marker || readOnly) || upd == (appendOnly || readOnly) || del != (!appendOnly && !keyTable && !marker && !readOnly) ||
			trunc || ref || trig {
			t.Errorf("%s: select %v insert %v update %v delete %v truncate %v references %v trigger %v",
				name, sel, ins, upd, del, trunc, ref, trig)
		}
	}
	if err := rows.Err(); err != nil {
		t.Fatal(err)
	}
	if tables < 20 {
		t.Fatalf("only %d tables checked", tables)
	}
	var createMimas, createPublic, owns, version bool
	if err := app.QueryRow(ctx(t), `SELECT has_schema_privilege('mimas', 'CREATE'), has_schema_privilege('public', 'CREATE'),
		EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
			WHERE n.nspname = 'mimas' AND pg_has_role(c.relowner, 'MEMBER')),
		has_table_privilege('public.goose_db_version', 'SELECT')`).Scan(&createMimas, &createPublic, &owns, &version); err != nil {
		t.Fatal(err)
	}
	if createMimas || createPublic || owns || !version {
		t.Fatalf("create on mimas %v, on public %v, owns objects %v, reads the schema version %v", createMimas, createPublic, owns, version)
	}
}

func TestTheApplicationRoleCannotChangeTheAuditLogOrTheSchema(t *testing.T) {
	d := withRoles(t)
	app := openAs(t, d.AppURL)
	if _, err := app.Exec(ctx(t), `INSERT INTO mimas.audit_events (actor_kind, action) VALUES ('system', 'test.event')`); err != nil {
		t.Fatalf("the application role must append to the audit log: %v", err)
	}
	for what, sql := range map[string]string{
		"update a record":            `UPDATE mimas.audit_events SET outcome = 'changed'`,
		"delete a record":            `DELETE FROM mimas.audit_events`,
		"truncate the log":           `TRUNCATE mimas.audit_events`,
		"disable its trigger":        `ALTER TABLE mimas.audit_events DISABLE TRIGGER audit_events_no_change`,
		"drop its trigger":           `DROP TRIGGER audit_events_no_change ON mimas.audit_events`,
		"create a table":             `CREATE TABLE mimas.extra (id int)`,
		"create in public":           `CREATE TABLE public.extra (id int)`,
		"become the owner":           `SET ROLE ` + pgx.Identifier{d.OwnerRole}.Sanitize(),
		"grant itself the owner":     `GRANT ` + pgx.Identifier{d.OwnerRole}.Sanitize() + ` TO ` + pgx.Identifier{d.AppRole}.Sanitize(),
		"purge without the function": `SELECT set_config('mimas.audit_purge', 'on', false); DELETE FROM mimas.audit_events`,
	} {
		_, err := app.Exec(ctx(t), sql)
		if err == nil {
			t.Errorf("%s: allowed", what)
			continue
		}
		var pgErr *pgconn.PgError
		if !errors.As(err, &pgErr) || (pgErr.Code != "42501" && pgErr.Code != "0LP01") {
			t.Errorf("%s: refused for another reason: %v", what, err)
		}
	}
	var records int
	if err := app.QueryRow(ctx(t), `SELECT count(*) FROM mimas.audit_events WHERE action = 'test.event' AND outcome IS NULL`).Scan(&records); err != nil || records != 1 {
		t.Fatalf("the record changed: %d %v", records, err)
	}
}
