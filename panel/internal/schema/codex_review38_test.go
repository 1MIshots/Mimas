package schema

import (
	"bytes"
	"crypto/sha256"
	"errors"
	"testing"

	"github.com/jackc/pgx/v5/pgconn"

	"github.com/1mishots/mimas/panel/internal/dbtest"
)

// Codex review of PR #38 (2026-12-02), reproduction tests moved here. One
// change: a grant the integration role of this server may not make (the
// test VPS role is not a superuser) skips the case instead of failing it.

func TestCodexServeRefusesOtherClusterWideRoles(t *testing.T) {
	for _, role := range []string{"pg_read_all_data", "pg_signal_backend"} {
		t.Run(role, func(t *testing.T) {
			d := withRoles(t)
			if err := execAs(t, dbtest.AdminURL(t), "GRANT "+ident(role)+" TO "+ident(d.AppRole)); err != nil {
				var pgErr *pgconn.PgError
				if errors.As(err, &pgErr) && pgErr.Code == "42501" {
					t.Skipf("the integration role cannot grant %s here: %v", role, err)
				}
				t.Fatal(err)
			}
			if err := CheckApplicationRole(ctx(t), openAs(t, d.AppURL)); !errors.Is(err, ErrRole) {
				t.Fatalf("serve accepted a member of %s: %v", role, err)
			}
		})
	}
}

func TestCodexServeRefusesCreateOnDatabase(t *testing.T) {
	d := withRoles(t)
	if err := execAs(t, dbtest.InDatabase(t, d.Name), "GRANT CREATE ON DATABASE "+ident(d.Name)+" TO "+ident(d.AppRole)); err != nil {
		t.Fatal(err)
	}
	checked := CheckApplicationRole(ctx(t), openAs(t, d.AppURL))
	if checked == nil {
		ddl := execAs(t, d.AppURL, "CREATE SCHEMA codex_extra")
		t.Fatalf("serve accepted CREATE ON DATABASE; CREATE SCHEMA returned %v", ddl)
	}
	if !errors.Is(checked, ErrRole) {
		t.Fatal(checked)
	}
}

// Migration 00015 turns each name of the throttle into its key without
// losing a lock; the key must be the one the login code computes
// (auth.throttleKey: SHA-256 of "mimas-login-throttle-v1\n" + name).
func TestTheThrottleKeepsItsLocksAcrossTheKeyMigration(t *testing.T) {
	d := dbtest.Fresh(t)
	if err := upToForTests(ctx(t), d.OwnerURL, 14); err != nil {
		t.Fatal(err)
	}
	owner := openAs(t, d.OwnerURL)
	if _, err := owner.Exec(ctx(t), `INSERT INTO mimas.login_throttle (username, failures, window_started_at, locked_until, last_failure_at)
		VALUES ('admin', 6, now(), now() + interval '10 minutes', now())`); err != nil {
		t.Fatal(err)
	}
	if _, err := Migrate(ctx(t), d.OwnerURL); err != nil {
		t.Fatal(err)
	}
	var key []byte
	var failures int
	var locked bool
	var plain bool
	if err := owner.QueryRow(ctx(t), `SELECT name_key, failures, locked_until > now(), row_to_json(t)::text LIKE '%admin%'
		FROM mimas.login_throttle t`).Scan(&key, &failures, &locked, &plain); err != nil {
		t.Fatal(err)
	}
	want := sha256.Sum256([]byte("mimas-login-throttle-v1\nadmin"))
	if !bytes.Equal(key, want[:]) || failures != 6 || !locked || plain {
		t.Fatalf("key %x (want %x), failures %d, still locked %v, name kept %v", key, want, failures, locked, plain)
	}
}
