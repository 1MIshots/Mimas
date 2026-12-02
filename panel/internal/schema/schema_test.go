package schema

import (
	"context"
	"errors"
	"sync"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/db"
	"github.com/1mishots/mimas/panel/internal/dbtest"
)

func ctx(t *testing.T) context.Context {
	t.Helper()
	c, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	t.Cleanup(cancel)
	return c
}

func TestExpectedVersionIsTheNewestEmbeddedMigration(t *testing.T) {
	v, err := ExpectedVersion()
	if err != nil || v < 1 {
		t.Fatalf("expected version = %d, %v", v, err)
	}
}

func TestMigrateEmptyDatabaseReachesTheExpectedVersion(t *testing.T) {
	url := dbtest.Fresh(t).OwnerURL
	applied, err := Migrate(ctx(t), url)
	if err != nil {
		t.Fatal(err)
	}
	expected, _ := ExpectedVersion()
	if len(applied) == 0 || applied[len(applied)-1] != expected {
		t.Fatalf("applied %v, expected up to %d", applied, expected)
	}
	pool, err := db.Open(ctx(t), url)
	if err != nil {
		t.Fatal(err)
	}
	defer pool.Close()
	if err := CheckVersion(ctx(t), pool); err != nil {
		t.Fatalf("migrated schema rejected: %v", err)
	}
}

func TestMigrateIsIdempotent(t *testing.T) {
	url := dbtest.Fresh(t).OwnerURL
	if _, err := Migrate(ctx(t), url); err != nil {
		t.Fatal(err)
	}
	applied, err := Migrate(ctx(t), url)
	if err != nil || len(applied) != 0 {
		t.Fatalf("second run applied %v, %v", applied, err)
	}
}

func TestConcurrentMigrationsAreSerialized(t *testing.T) {
	// Without the session lock one round fails in about 4 of 5 attempts, so five
	// rounds make an unserialized migrate escape with probability ~0.03%.
	for round := range 5 {
		url := dbtest.Fresh(t).OwnerURL
		const runs = 12
		var wg sync.WaitGroup
		errs := make(chan error, runs)
		start := make(chan struct{}) // all runs race for the same empty database at once
		for range runs {
			wg.Add(1)
			go func() {
				defer wg.Done()
				<-start
				_, err := Migrate(ctx(t), url)
				errs <- err
			}()
		}
		close(start)
		wg.Wait()
		close(errs)
		for err := range errs {
			if err != nil {
				t.Fatalf("round %d, concurrent migrate: %v", round, err)
			}
		}
		pool, err := db.Open(ctx(t), url)
		if err != nil {
			t.Fatal(err)
		}
		err = CheckVersion(ctx(t), pool)
		pool.Close()
		if err != nil {
			t.Fatal(err)
		}
	}
}

func TestDownAndUpRoundTripForDevelopment(t *testing.T) {
	url := dbtest.Fresh(t).OwnerURL
	if _, err := Migrate(ctx(t), url); err != nil {
		t.Fatal(err)
	}
	if err := downToZeroForTests(ctx(t), url); err != nil {
		t.Fatalf("down: %v", err)
	}
	pool, err := db.Open(ctx(t), url)
	if err != nil {
		t.Fatal(err)
	}
	defer pool.Close()
	var tables int
	if err := pool.QueryRow(ctx(t), `SELECT count(*) FROM pg_tables WHERE schemaname = 'mimas'`).Scan(&tables); err != nil {
		t.Fatal(err)
	}
	if tables != 0 {
		t.Fatalf("down left %d tables", tables)
	}
	if _, err := Migrate(ctx(t), url); err != nil {
		t.Fatalf("up after down: %v", err)
	}
	if err := CheckVersion(ctx(t), pool); err != nil {
		t.Fatal(err)
	}
}

func TestCheckVersionRefusesAnUnmigratedOrOlderSchema(t *testing.T) {
	url := dbtest.Fresh(t).OwnerURL
	pool, err := db.Open(ctx(t), url)
	if err != nil {
		t.Fatal(err)
	}
	defer pool.Close()
	if err := CheckVersion(ctx(t), pool); !errors.Is(err, ErrSchemaMismatch) {
		t.Fatalf("unmigrated database = %v", err)
	}
	if _, err := Migrate(ctx(t), url); err != nil {
		t.Fatal(err)
	}
	if _, err := pool.Exec(ctx(t), `DELETE FROM public.goose_db_version
		WHERE version_id = (SELECT max(version_id) FROM public.goose_db_version)`); err != nil {
		t.Fatal(err)
	}
	if err := CheckVersion(ctx(t), pool); !errors.Is(err, ErrSchemaMismatch) {
		t.Fatalf("older schema = %v", err)
	}
}

func TestCheckVersionRefusesANewerSchema(t *testing.T) {
	url := dbtest.Fresh(t).OwnerURL
	if _, err := Migrate(ctx(t), url); err != nil {
		t.Fatal(err)
	}
	pool, err := db.Open(ctx(t), url)
	if err != nil {
		t.Fatal(err)
	}
	defer pool.Close()
	expected, _ := ExpectedVersion()
	if _, err := pool.Exec(ctx(t), `INSERT INTO public.goose_db_version (version_id, is_applied) VALUES ($1, true)`,
		expected+1); err != nil {
		t.Fatal(err)
	}
	if err := CheckVersion(ctx(t), pool); !errors.Is(err, ErrSchemaMismatch) {
		t.Fatalf("schema from a newer panel = %v", err)
	}
}

// Migrations are forward-only in production: an existing v1 database is
// upgraded in place and keeps its rows.
func TestUpgradeFromVersionOneKeepsData(t *testing.T) {
	url := dbtest.Fresh(t).OwnerURL
	if err := upToForTests(ctx(t), url, 1); err != nil {
		t.Fatal(err)
	}
	pool, err := db.Open(ctx(t), url)
	if err != nil {
		t.Fatal(err)
	}
	defer pool.Close()
	if _, err := pool.Exec(ctx(t), `INSERT INTO mimas.users (handle) VALUES ('kept')`); err != nil {
		t.Fatal(err)
	}
	applied, err := Migrate(ctx(t), url)
	if err != nil || len(applied) == 0 || applied[0] != 2 {
		t.Fatalf("upgrade applied %v: %v", applied, err)
	}
	var handle string
	if err := pool.QueryRow(ctx(t), `SELECT handle FROM mimas.users`).Scan(&handle); err != nil || handle != "kept" {
		t.Fatalf("row after upgrade: %q %v", handle, err)
	}
	if err := CheckVersion(ctx(t), pool); err != nil {
		t.Fatal(err)
	}
}

// ADR-0018: a v2 token with rights scopes but no integration is revoked by
// the upgrade, so it can never act on another integration's rights.
func TestUpgradeRevokesRightsTokensWithoutAnIntegration(t *testing.T) {
	url := dbtest.Fresh(t).OwnerURL
	if err := upToForTests(ctx(t), url, 2); err != nil {
		t.Fatal(err)
	}
	pool, err := db.Open(ctx(t), url)
	if err != nil {
		t.Fatal(err)
	}
	defer pool.Close()
	if _, err := pool.Exec(ctx(t), `WITH a AS (INSERT INTO mimas.admins (username, password_hash) VALUES ('admin', 'pbkdf2-sha256$x') RETURNING id)
		INSERT INTO mimas.api_tokens (name, token_hash, scopes, created_by, expires_at)
		SELECT n, decode(repeat(h, 32), 'hex'), s, a.id, now() + interval '1 day'
		FROM a, (VALUES ('rights', '01', ARRAY['entitlements:write']), ('users', '02', ARRAY['users:read'])) AS v(n, h, s)`); err != nil {
		t.Fatal(err)
	}
	if _, err := Migrate(ctx(t), url); err != nil {
		t.Fatal(err)
	}
	var rightsRevoked, usersRevoked bool
	if err := pool.QueryRow(ctx(t), `SELECT
		(SELECT revoked_at IS NOT NULL FROM mimas.api_tokens WHERE name = 'rights'),
		(SELECT revoked_at IS NOT NULL FROM mimas.api_tokens WHERE name = 'users')`).Scan(&rightsRevoked, &usersRevoked); err != nil {
		t.Fatal(err)
	}
	if !rightsRevoked || usersRevoked {
		t.Fatalf("after upgrade: rights token revoked %v, users token revoked %v", rightsRevoked, usersRevoked)
	}
}
