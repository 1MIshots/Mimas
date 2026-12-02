package schema

import (
	"errors"
	"strings"
	"testing"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"

	"github.com/1mishots/mimas/panel/internal/dbtest"
)

// ADR-0025, owner's answer to В19: `serve` refuses to run as the owner of the
// database or as an over-privileged role — including a role that could take
// the owner's rights through membership in another role.

func execAs(t *testing.T, url, sql string) error {
	t.Helper()
	conn, err := pgx.Connect(ctx(t), url)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close(ctx(t))
	_, err = conn.Exec(ctx(t), sql)
	return err
}

func ident(name string) string { return pgx.Identifier{name}.Sanitize() }

func TestTheApplicationRolePassesTheCheck(t *testing.T) {
	d := withRoles(t)
	if err := CheckApplicationRole(ctx(t), openAs(t, d.AppURL)); err != nil {
		t.Fatal(err)
	}
}

func TestServeRefusesTheOwnerAndOverPrivilegedRoles(t *testing.T) {
	cases := []struct {
		name  string
		as    func(d dbtest.Database) string // URL the panel would use
		setup func(t *testing.T, d dbtest.Database) error
		want  string
	}{
		{"the schema owner", func(d dbtest.Database) string { return d.OwnerURL }, nil, "owner"},
		{"the integration role (creates databases or is a superuser)", func(d dbtest.Database) string { return dbtest.InDatabase(t, d.Name) }, nil, ""},
		{"a direct member of the owner", nil, func(t *testing.T, d dbtest.Database) error {
			return execAs(t, dbtest.AdminURL(t), "GRANT "+ident(d.OwnerRole)+" TO "+ident(d.AppRole))
		}, "owner"},
		{"a member of the owner without inherit, able to SET ROLE", nil, func(t *testing.T, d dbtest.Database) error {
			return execAs(t, dbtest.AdminURL(t), "GRANT "+ident(d.OwnerRole)+" TO "+ident(d.AppRole)+" WITH INHERIT FALSE, SET TRUE")
		}, "owner"},
		{"a member of the owner through another role", nil, func(t *testing.T, d dbtest.Database) error {
			middle := d.AppRole + "_mid"
			t.Cleanup(func() { _ = execAs(t, dbtest.AdminURL(t), "DROP ROLE IF EXISTS "+ident(middle)) })
			return execAs(t, dbtest.AdminURL(t), "CREATE ROLE "+ident(middle)+" NOLOGIN; GRANT "+ident(d.OwnerRole)+" TO "+ident(middle)+
				"; GRANT "+ident(middle)+" TO "+ident(d.AppRole))
		}, "owner"},
		{"able to become a role that may create databases", nil, func(t *testing.T, d dbtest.Database) error {
			middle := d.AppRole + "_cdb"
			t.Cleanup(func() { _ = execAs(t, dbtest.AdminURL(t), "DROP ROLE IF EXISTS "+ident(middle)) })
			return execAs(t, dbtest.AdminURL(t), "CREATE ROLE "+ident(middle)+" NOLOGIN CREATEDB; GRANT "+ident(middle)+" TO "+
				ident(d.AppRole)+" WITH INHERIT FALSE, SET TRUE")
		}, "createdb"},
		{"able to become a role with CREATE on the schema", nil, func(t *testing.T, d dbtest.Database) error {
			middle := d.AppRole + "_cre"
			t.Cleanup(func() {
				_ = execAs(t, d.OwnerURL, "REVOKE CREATE ON SCHEMA mimas FROM "+ident(middle))
				_ = execAs(t, dbtest.AdminURL(t), "DROP ROLE IF EXISTS "+ident(middle))
			})
			if err := execAs(t, dbtest.AdminURL(t), "CREATE ROLE "+ident(middle)+" NOLOGIN; GRANT "+ident(middle)+" TO "+
				ident(d.AppRole)+" WITH INHERIT FALSE, SET TRUE"); err != nil {
				return err
			}
			return execAs(t, d.OwnerURL, "GRANT CREATE ON SCHEMA mimas TO "+ident(middle))
		}, "create on schema mimas"},
		{"a role that may create roles", nil, func(t *testing.T, d dbtest.Database) error {
			return execAs(t, dbtest.AdminURL(t), "ALTER ROLE "+ident(d.AppRole)+" CREATEROLE")
		}, "createrole"},
		{"a role that may create databases", nil, func(t *testing.T, d dbtest.Database) error {
			return execAs(t, dbtest.AdminURL(t), "ALTER ROLE "+ident(d.AppRole)+" CREATEDB")
		}, "createdb"},
		{"a role with CREATE on the schema", nil, func(t *testing.T, d dbtest.Database) error {
			return execAs(t, d.OwnerURL, "GRANT CREATE ON SCHEMA mimas TO "+ident(d.AppRole))
		}, "create on schema mimas"},
		// Codex review of #38: CREATE on the database lets a role create new
		// schemas; neither CREATEDB nor CREATE on a schema covers it.
		{"a role with CREATE on the database", nil, func(t *testing.T, d dbtest.Database) error {
			return execAs(t, dbtest.InDatabase(t, d.Name), "GRANT CREATE ON DATABASE "+ident(d.Name)+" TO "+ident(d.AppRole))
		}, "has create on the database"},
		{"a role with CREATE on public", nil, func(t *testing.T, d dbtest.Database) error {
			return execAs(t, dbtest.InDatabase(t, d.Name), "GRANT CREATE ON SCHEMA public TO "+ident(d.AppRole))
		}, "create on schema public"},
		{"a role that may rewrite the audit log", nil, func(t *testing.T, d dbtest.Database) error {
			return execAs(t, d.OwnerURL, "GRANT UPDATE, DELETE ON mimas.audit_events TO "+ident(d.AppRole))
		}, "audit"},
		{"a role that may truncate a table", nil, func(t *testing.T, d dbtest.Database) error {
			return execAs(t, d.OwnerURL, "GRANT TRUNCATE ON mimas.nodes TO "+ident(d.AppRole))
		}, "truncate"},
		{"a member of pg_write_all_data", nil, func(t *testing.T, d dbtest.Database) error {
			return execAs(t, dbtest.AdminURL(t), "GRANT pg_write_all_data TO "+ident(d.AppRole))
		}, "pg_write_all_data"},
		// No table rights at all, only powers over the server: only the
		// check of predefined roles refuses it.
		{"a member of pg_execute_server_program", nil, func(t *testing.T, d dbtest.Database) error {
			return execAs(t, dbtest.AdminURL(t), "GRANT pg_execute_server_program TO "+ident(d.AppRole))
		}, "is a member of the predefined role pg_execute_server_program"},
		// Codex review of #38: every predefined role is refused, not a list of
		// five — reading all data and signalling other backends included.
		{"a member of pg_read_all_data", nil, func(t *testing.T, d dbtest.Database) error {
			return execAs(t, dbtest.AdminURL(t), "GRANT pg_read_all_data TO "+ident(d.AppRole))
		}, "is a member of the predefined role pg_read_all_data"},
		{"a member of pg_signal_backend", nil, func(t *testing.T, d dbtest.Database) error {
			return execAs(t, dbtest.AdminURL(t), "GRANT pg_signal_backend TO "+ident(d.AppRole))
		}, "is a member of the predefined role pg_signal_backend"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			d := withRoles(t)
			if c.setup != nil {
				if err := c.setup(t, d); err != nil {
					var pgErr *pgconn.PgError
					if errors.As(err, &pgErr) && pgErr.Code == "42501" {
						// The integration role of this server may not grant it
						// (the test VPS role is not a superuser); CI covers it.
						t.Skipf("the integration role cannot set this up here: %v", err)
					}
					t.Fatal(err)
				}
			}
			url := d.AppURL
			if c.as != nil {
				url = c.as(d)
			}
			err := CheckApplicationRole(ctx(t), openAs(t, url))
			if !errors.Is(err, ErrRole) {
				t.Fatalf("not refused: %v", err)
			}
			if c.want != "" && !strings.Contains(err.Error(), c.want) {
				t.Fatalf("refused for another reason: %v", err)
			}
		})
	}
}
