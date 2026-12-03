package schema

import (
	"testing"

	"github.com/1mishots/mimas/panel/internal/dbtest"
)

// ADR-0023 В3-а, A2 step 4, the safe transition: before migration 21 no
// account has TOTP, so a session issued then would bypass the mandatory
// second factor. The upgrade revokes every such session and keeps the
// accounts; the next login of each account goes through enrollment.
func TestTheTOTPUpgradeRevokesEarlierSessions(t *testing.T) {
	d := dbtest.Fresh(t)
	if err := upToForTests(ctx(t), d.OwnerURL, 20); err != nil {
		t.Fatal(err)
	}
	owner := openAs(t, d.OwnerURL)
	if _, err := owner.Exec(ctx(t), `INSERT INTO mimas.admins (username, password_hash, role) VALUES ('admin', 'pbkdf2-sha256$x', 'administrator');
		INSERT INTO mimas.admin_sessions (admin_id, token_hash, expires_at, transport)
			SELECT id, decode(repeat('01', 32), 'hex'), now() + interval '1 hour', 'bearer' FROM mimas.admins;
		INSERT INTO mimas.admin_sessions (admin_id, token_hash, created_at, last_seen_at, expires_at, transport, revoked_at)
			SELECT id, decode(repeat('02', 32), 'hex'), now() - interval '2 days', now() - interval '2 days', now() + interval '1 hour', 'bearer',
				now() - interval '1 day' FROM mimas.admins`); err != nil {
		t.Fatal(err)
	}
	if _, err := Migrate(ctx(t), d.OwnerURL); err != nil {
		t.Fatal(err)
	}
	var live, accounts, oldRevocation int
	if err := owner.QueryRow(ctx(t), `SELECT
		(SELECT count(*) FROM mimas.admin_sessions WHERE revoked_at IS NULL),
		(SELECT count(*) FROM mimas.admins),
		(SELECT count(*) FROM mimas.admin_sessions WHERE revoked_at < now() - interval '12 hours')`).Scan(&live, &accounts, &oldRevocation); err != nil {
		t.Fatal(err)
	}
	if live != 0 || accounts != 1 || oldRevocation != 1 {
		t.Fatalf("after the upgrade: %d live sessions, %d accounts, %d earlier revocations kept", live, accounts, oldRevocation)
	}
}

// The database itself keeps TOTP mandatory: whatever the application
// does, a full session exists only for an account with a confirmed seed,
// and only a full session holds a confirmation.
func TestTheDatabaseRefusesAFullSessionWithoutTOTP(t *testing.T) {
	d := withRoles(t)
	app := openAs(t, d.AppURL)
	if _, err := app.Exec(ctx(t), `INSERT INTO mimas.admins (username, password_hash, role) VALUES ('admin', 'pbkdf2-sha256$x', 'administrator')`); err != nil {
		t.Fatal(err)
	}
	insert := `INSERT INTO mimas.admin_sessions (admin_id, token_hash, expires_at, transport, stage)
		SELECT id, decode($1, 'hex'), now() + interval '1 hour', 'bearer', $2 FROM mimas.admins`
	if _, err := app.Exec(ctx(t), insert, repeatHex("01"), "full"); err == nil {
		t.Fatal("a full session of an account without TOTP was stored")
	}
	if _, err := app.Exec(ctx(t), insert, repeatHex("02"), "enrollment"); err != nil {
		t.Fatal(err)
	}
	for _, sql := range []string{
		`UPDATE mimas.admin_sessions SET stage = 'full'`,
		`UPDATE mimas.admin_sessions SET confirmed_until = now() + interval '5 minutes'`,
		`INSERT INTO mimas.admin_sessions (admin_id, token_hash, expires_at, transport) SELECT id, decode(repeat('03', 32), 'hex'), now() + interval '1 hour', 'bearer' FROM mimas.admins`,
	} {
		if _, err := app.Exec(ctx(t), sql); err == nil {
			t.Errorf("the database accepted: %s", sql)
		}
	}
}

func repeatHex(b string) string {
	out := ""
	for range 32 {
		out += b
	}
	return out
}
