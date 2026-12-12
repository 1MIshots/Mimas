// Package dbtest creates disposable PostgreSQL databases for integration
// tests. It is test support only and is never used by the panel binary.
//
// MIMAS_TEST_DATABASE_URL points at a server where the role may CREATE
// DATABASE and CREATE ROLE. With MIMAS_TEST_DATABASE_REQUIRED=1 (CI) a
// missing URL fails the test instead of skipping it.
//
// ADR-0025: every test database comes with two roles of its own, like a real
// installation — an owner that runs the migrations and an application role
// (a member of the group role mimas_app, to which the migrations grant
// privileges) that the code under test uses. Roles are global in a
// PostgreSQL cluster, so each test creates and drops its own; only the group
// role mimas_app is shared.
package dbtest

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"net/url"
	"os"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
)

// AppGroup is the role the migrations grant the application privileges to.
const AppGroup = "mimas_app"

// AdminURL returns the integration server URL or skips/fails the test.
func AdminURL(t testing.TB) string {
	t.Helper()
	u := os.Getenv("MIMAS_TEST_DATABASE_URL")
	if u == "" {
		if os.Getenv("MIMAS_TEST_DATABASE_REQUIRED") == "1" {
			t.Fatal("MIMAS_TEST_DATABASE_URL is required in this run")
		}
		t.Skip("set MIMAS_TEST_DATABASE_URL to run PostgreSQL integration tests")
	}
	return u
}

// Database is a fresh test database and the URLs of its two roles.
type Database struct {
	Name      string
	OwnerRole string
	AppRole   string
	// OwnerURL connects as the owner of the schema: migrations, and the
	// few tests that change the schema themselves.
	OwnerURL string
	// AppURL connects as the application role, as `serve` does.
	AppURL string
}

func random(t testing.TB, n int) string {
	t.Helper()
	b := make([]byte, n)
	if _, err := rand.Read(b); err != nil {
		t.Fatal(err)
	}
	return hex.EncodeToString(b)
}

func connect(t testing.TB, ctx context.Context, rawURL string) *pgx.Conn {
	t.Helper()
	conn, err := pgx.Connect(ctx, rawURL)
	if err != nil {
		t.Fatalf("connect to the integration server: %v", err)
	}
	return conn
}

func exec(t testing.TB, ctx context.Context, conn *pgx.Conn, what, sql string) {
	t.Helper()
	if _, err := conn.Exec(ctx, sql); err != nil {
		t.Fatalf("%s: %v", what, err)
	}
}

func withUser(t testing.TB, rawURL, database, user, password string) string {
	t.Helper()
	parsed, err := url.Parse(rawURL)
	if err != nil {
		t.Fatal(err)
	}
	parsed.Path = "/" + database
	if user != "" { // otherwise the integration role of rawURL
		parsed.User = url.UserPassword(user, password)
	}
	return parsed.String()
}

// InDatabase is the integration role's URL for the named database.
func InDatabase(t testing.TB, name string) string {
	t.Helper()
	return withUser(t, AdminURL(t), name, "", "")
}

// RestoreTarget creates another disposable database with the original
// owner's name and grants. pg_restore must restore the original ACLs.
func RestoreTarget(t testing.TB, source Database, suffix string) Database {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	admin := connect(t, ctx, AdminURL(t))
	defer admin.Close(ctx)
	d := source
	d.Name += "_" + suffix
	quoted, owner := pgx.Identifier{d.Name}.Sanitize(), pgx.Identifier{d.OwnerRole}.Sanitize()
	exec(t, ctx, admin, "create restore target", "CREATE DATABASE "+quoted)
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
		defer cancel()
		conn := connect(t, ctx, AdminURL(t))
		defer conn.Close(ctx)
		exec(t, ctx, conn, "drop restore target", "DROP DATABASE "+quoted+" WITH (FORCE)")
	})
	exec(t, ctx, admin, "allow schema creation", "GRANT CREATE ON DATABASE "+quoted+" TO "+owner)
	inDB := connect(t, ctx, InDatabase(t, d.Name))
	defer inDB.Close(ctx)
	exec(t, ctx, inDB, "allow migration table", "GRANT CREATE ON SCHEMA public TO "+owner)
	d.OwnerURL = withUser(t, source.OwnerURL, d.Name, "", "")
	d.AppURL = withUser(t, source.AppURL, d.Name, "", "")
	return d
}

// Fresh creates an empty database, an owner role allowed to create the
// schema in it, and an application role in the group mimas_app; all three
// are dropped at cleanup.
func Fresh(t testing.TB) Database {
	t.Helper()
	admin := AdminURL(t)
	suffix := random(t, 6)
	d := Database{
		Name:      "mimas_test_" + suffix,
		OwnerRole: "mimas_test_" + suffix + "_owner",
		AppRole:   "mimas_test_" + suffix + "_app",
	}
	ownerPassword, appPassword := random(t, 24), random(t, 24)
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	conn := connect(t, ctx, admin)
	defer conn.Close(ctx)
	// The shared group: created once, by whichever test comes first.
	exec(t, ctx, conn, "create the group role", `DO $$ BEGIN
		CREATE ROLE `+AppGroup+` NOLOGIN;
	EXCEPTION WHEN duplicate_object OR unique_violation THEN NULL;
	END $$`)
	owner, app, db := pgx.Identifier{d.OwnerRole}.Sanitize(), pgx.Identifier{d.AppRole}.Sanitize(), pgx.Identifier{d.Name}.Sanitize()
	exec(t, ctx, conn, "create the owner role", "CREATE ROLE "+owner+" LOGIN PASSWORD '"+ownerPassword+"'")
	exec(t, ctx, conn, "create the application role", "CREATE ROLE "+app+" LOGIN PASSWORD '"+appPassword+"' IN ROLE "+AppGroup)
	t.Cleanup(func() {
		// DROP DATABASE forces a checkpoint; under WSL2 its fsync once took 36 s.
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
		defer cancel()
		conn, err := pgx.Connect(ctx, admin)
		if err != nil {
			t.Errorf("drop test database: %v", err)
			return
		}
		defer conn.Close(ctx)
		for _, sql := range []string{"DROP DATABASE IF EXISTS " + db + " WITH (FORCE)", "DROP ROLE IF EXISTS " + app, "DROP ROLE IF EXISTS " + owner} {
			if _, err := conn.Exec(ctx, sql); err != nil {
				t.Errorf("clean up the test database: %v", err)
			}
		}
	})
	exec(t, ctx, conn, "create test database", "CREATE DATABASE "+db)
	exec(t, ctx, conn, "let the owner create the schema", "GRANT CREATE ON DATABASE "+db+" TO "+owner)
	// public is owned by the database owner (the integration role); the
	// migration tool keeps its version table there.
	inDB := connect(t, ctx, withUser(t, admin, d.Name, "", ""))
	defer inDB.Close(ctx)
	exec(t, ctx, inDB, "let the owner use public", "GRANT CREATE ON SCHEMA public TO "+owner)
	d.OwnerURL = withUser(t, admin, d.Name, d.OwnerRole, ownerPassword)
	d.AppURL = withUser(t, admin, d.Name, d.AppRole, appPassword)
	return d
}
