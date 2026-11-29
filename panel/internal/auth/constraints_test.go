package auth

import (
	"errors"
	"testing"

	"github.com/jackc/pgx/v5/pgconn"
)

// The database itself refuses what the service already refuses, so a bug
// or a manual SQL session cannot create a second setup or an unknown scope.

func sqlState(err error) string {
	var pg *pgconn.PgError
	if errors.As(err, &pg) {
		return pg.Code
	}
	return ""
}

func TestDatabaseAllowsOnlyOneCompletedSetup(t *testing.T) {
	s, pool := fixture(t)
	setUp(t, s)
	_, err := pool.Exec(testCtx(t), `INSERT INTO mimas.panel_setup (admin_id, setup_token_id)
		SELECT a.id, st.id FROM mimas.admins a, mimas.setup_tokens st`)
	if c := sqlState(err); c != "23505" {
		t.Fatalf("second setup row: %v (SQLSTATE %s)", err, c)
	}
	_, err = pool.Exec(testCtx(t), `INSERT INTO mimas.panel_setup (singleton, admin_id, setup_token_id)
		SELECT false, a.id, st.id FROM mimas.admins a, mimas.setup_tokens st`)
	if c := sqlState(err); c != "23514" {
		t.Fatalf("setup row beside the singleton: %v (SQLSTATE %s)", err, c)
	}
}

func TestDatabaseRefusesUnknownScopesAndShortDigests(t *testing.T) {
	s, pool := fixture(t)
	setUp(t, s)
	insert := `INSERT INTO mimas.api_tokens (name, token_hash, scopes, created_by, expires_at)
		SELECT 'x', $1, $2, id, now() + interval '1 hour' FROM mimas.admins`
	full := make([]byte, 32)
	for _, c := range []struct {
		digest []byte
		scopes []string
	}{
		{full, []string{"admin"}},
		{full, []string{}},
		{full[:16], []string{ScopeUsersRead}},
	} {
		if _, err := pool.Exec(testCtx(t), insert, c.digest, c.scopes); sqlState(err) != "23514" {
			t.Fatalf("api token %v accepted by the database: %v", c.scopes, err)
		}
	}
	if _, err := pool.Exec(testCtx(t), insert, full, []string{ScopeUsersRead}); err != nil {
		t.Fatalf("valid row refused: %v", err)
	}
}
