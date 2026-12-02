package schema

import (
	"crypto/sha256"
	"errors"
	"testing"

	"github.com/1mishots/mimas/panel/internal/dbtest"
)

// ADR-0028, migration 19: the SHA-256 counters of an installation become
// version 0 with their failures and locks intact.
func TestThrottleUpgradeKeepsTheSHA256Counters(t *testing.T) {
	d := dbtest.Fresh(t)
	if err := upToForTests(ctx(t), d.OwnerURL, 18); err != nil {
		t.Fatal(err)
	}
	key := sha256.Sum256([]byte("mimas-login-throttle-v1\nadmin"))
	if err := execAs(t, d.OwnerURL, `INSERT INTO mimas.login_throttle (name_key, failures, window_started_at, locked_until, last_failure_at)
		VALUES ('\x`+hexOf(key[:])+`', 6, now(), now() + interval '15 minutes', now())`); err != nil {
		t.Fatal(err)
	}
	if _, err := Migrate(ctx(t), d.OwnerURL); err != nil {
		t.Fatal(err)
	}
	owner := openAs(t, d.OwnerURL)
	var version int64
	var failures int
	var locked, marker bool
	if err := owner.QueryRow(ctx(t), `SELECT key_version, failures, locked_until > now(),
		(SELECT retired_at IS NULL FROM mimas.login_throttle_legacy WHERE singleton)
		FROM mimas.login_throttle WHERE name_key = $1`, key[:]).Scan(&version, &failures, &locked, &marker); err != nil {
		t.Fatal(err)
	}
	if version != 0 || failures != 6 || !locked || !marker {
		t.Fatalf("version %d, failures %d, locked %v, version 0 active %v", version, failures, locked, marker)
	}
	var pk string
	if err := owner.QueryRow(ctx(t), `SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'login_throttle_pkey'`).Scan(&pk); err != nil {
		t.Fatal(err)
	}
	if pk != "PRIMARY KEY (key_version, name_key)" {
		t.Fatalf("primary key %q", pk)
	}
}

func hexOf(b []byte) string {
	const digits = "0123456789abcdef"
	out := make([]byte, 0, 2*len(b))
	for _, c := range b {
		out = append(out, digits[c>>4], digits[c&15])
	}
	return string(out)
}

// The application can neither create nor delete the version 0 marker:
// without it the panel would not know whether SHA-256 counters still act.
func TestTheVersion0MarkerCannotBeDeletedByTheApplication(t *testing.T) {
	d := withRoles(t)
	app := openAs(t, d.AppURL)
	for _, sql := range []string{
		`DELETE FROM mimas.login_throttle_legacy`,
		`TRUNCATE mimas.login_throttle_legacy`,
		`INSERT INTO mimas.login_throttle_legacy (singleton) VALUES (true) ON CONFLICT DO NOTHING`,
	} {
		if _, err := app.Exec(ctx(t), sql); err == nil {
			t.Errorf("application: %s", sql)
		}
	}
	if err := execAs(t, d.OwnerURL, "GRANT DELETE ON mimas.login_throttle_legacy TO "+ident(d.AppRole)); err != nil {
		t.Fatal(err)
	}
	if err := CheckApplicationRole(ctx(t), openAs(t, d.AppURL)); !errors.Is(err, ErrRole) {
		t.Fatalf("a role that may delete the version 0 marker accepted: %v", err)
	}
}
