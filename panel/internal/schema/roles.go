package schema

import (
	"context"
	"errors"
	"fmt"
	"strings"

	"github.com/jackc/pgx/v5/pgxpool"
)

// ErrRole means the panel is connected with a role that is not allowed to
// serve (ADR-0025, owner's answer to В19).
var ErrRole = errors.New("the database role is not allowed to serve")

// CheckApplicationRole refuses a connection that could act as an
// over-privileged role. It checks the session's role and every role the
// session may become or inherit from — any membership, direct or through
// other roles, with or without INHERIT (a SET ROLE away). Refused, for any
// of these roles: a superuser, or a role that may create roles or databases,
// replicate or bypass row security; the owner of the schema mimas, of an
// object in it or of the database; any predefined role (pg_*: the panel
// needs none, and each gives powers beyond its own data — reading all
// data, signalling other sessions, server files; Codex review of #38);
// CREATE on the database (new schemas), on mimas or on public; UPDATE or
// DELETE on the audit log, DELETE on the key registry or key lifecycle markers, INSERT or DELETE
// on the delivery metadata control row (ADR-0028/0029), or TRUNCATE on any table. `serve` and
// `setup-token` run only after this check; `migrate` uses the owner's
// connection instead.
func CheckApplicationRole(ctx context.Context, pool *pgxpool.Pool) error {
	rows, err := pool.Query(ctx, `SELECT rolname FROM pg_roles WHERE pg_has_role(session_user, oid, 'MEMBER')
		ORDER BY rolname <> session_user, rolname`)
	if err != nil {
		return errors.New("the database role could not be read")
	}
	var roles []string
	for rows.Next() {
		var role string
		if err := rows.Scan(&role); err != nil {
			rows.Close()
			return errors.New("the database role could not be read")
		}
		roles = append(roles, role)
	}
	rows.Close()
	if rows.Err() != nil || len(roles) == 0 {
		return errors.New("the database role could not be read")
	}
	var problems []string
	for _, role := range roles {
		// pg_ names are reserved for the predefined roles of PostgreSQL.
		if strings.HasPrefix(role, "pg_") {
			problems = append(problems, fmt.Sprintf("%s: is a member of the predefined role %s", roles[0], role))
		}
		found, err := roleProblems(ctx, pool, role)
		if err != nil {
			return errors.New("the database role could not be checked")
		}
		for _, p := range found {
			problems = append(problems, fmt.Sprintf("%s: %s", role, p))
		}
	}
	if len(problems) > 0 {
		shown := problems
		if len(shown) > 8 { // a superuser is a member of every role
			shown = append(shown[:8:8], fmt.Sprintf("and %d more", len(problems)-8))
		}
		return fmt.Errorf("%w: %s (connect `serve` as mimas_app; docs/runbooks/database-roles.md)", ErrRole, strings.Join(shown, "; "))
	}
	return nil
}

func roleProblems(ctx context.Context, pool *pgxpool.Pool, user string) ([]string, error) {
	var problems []string
	var super, createRole, createDB, replication, bypassRLS bool
	if err := pool.QueryRow(ctx, `SELECT rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls
		FROM pg_roles WHERE rolname = $1`, user).Scan(&super, &createRole, &createDB, &replication, &bypassRLS); err != nil {
		return nil, err
	}
	for _, a := range []struct {
		name string
		has  bool
	}{{"superuser", super}, {"createrole", createRole}, {"createdb", createDB}, {"replication", replication}, {"bypassrls", bypassRLS}} {
		if a.has {
			problems = append(problems, "has "+a.name)
		}
	}
	// Every role that owns the schema, an object in it or the database.
	rows, err := pool.Query(ctx, `WITH owners AS (
			SELECT nspowner AS owner FROM pg_namespace WHERE nspname = 'mimas'
			UNION SELECT c.relowner FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'mimas'
			UNION SELECT p.proowner FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'mimas'
			UNION SELECT t.typowner FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace WHERE n.nspname = 'mimas'
			UNION SELECT datdba FROM pg_database WHERE datname = current_database())
		SELECT r.rolname FROM owners o JOIN pg_roles r ON r.oid = o.owner
		WHERE pg_has_role($1, o.owner, 'MEMBER') ORDER BY 1`, user)
	if err != nil {
		return nil, err
	}
	for rows.Next() {
		var owner string
		if err := rows.Scan(&owner); err != nil {
			rows.Close()
			return nil, err
		}
		problems = append(problems, "is or may become the owner "+owner)
	}
	rows.Close()
	if err := rows.Err(); err != nil {
		return nil, err
	}
	var createDatabase, createMimas, createPublic, auditChange, keyDelete, truncate bool
	if err := pool.QueryRow(ctx, `SELECT
			has_database_privilege($1, current_database(), 'CREATE'),
			coalesce(has_schema_privilege($1, 'mimas', 'CREATE'), false),
			coalesce(has_schema_privilege($1, 'public', 'CREATE'), false),
			-- By oid: a name would need USAGE on mimas, which a refused role may lack.
			EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
				WHERE n.nspname = 'mimas' AND c.relname = 'audit_events'
				AND (has_table_privilege($1, c.oid, 'UPDATE') OR has_table_privilege($1, c.oid, 'DELETE'))),
			EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
				WHERE n.nspname='mimas' AND c.relname IN ('encryption_keys','keyring_control','login_throttle_legacy','backup_telegram_key_state','backup_telegram_metadata') AND (has_table_privilege($1,c.oid,'DELETE') OR (c.relname='backup_telegram_metadata' AND has_table_privilege($1,c.oid,'INSERT')))),
			EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
				WHERE n.nspname = 'mimas' AND c.relkind IN ('r', 'p') AND has_table_privilege($1, c.oid, 'TRUNCATE'))`,
		user).Scan(&createDatabase, &createMimas, &createPublic, &auditChange, &keyDelete, &truncate); err != nil {
		return nil, err
	}
	if createDatabase {
		problems = append(problems, "has create on the database")
	}
	if createMimas {
		problems = append(problems, "has create on schema mimas")
	}
	if createPublic {
		problems = append(problems, "has create on schema public")
	}
	if auditChange {
		problems = append(problems, "may update or delete audit records")
	}
	if keyDelete {
		problems = append(problems, "may delete key metadata or insert/delete protected delivery metadata")
	}
	if truncate {
		problems = append(problems, "may truncate a table")
	}
	return problems, nil
}
