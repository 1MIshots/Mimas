// Package schema applies and verifies the panel database schema.
//
// ADR-0002: migrations are never applied automatically at start-up; the
// operator runs `mimas-panel migrate` (backup -> copy -> migrate -> start).
// At start the panel compares the database version with the one it was
// built for and does not serve on a mismatch. A PostgreSQL session lock
// serializes concurrent migrate runs. Production is forward-only.
package schema

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"io/fs"
	"strconv"
	"strings"

	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"
	_ "github.com/jackc/pgx/v5/stdlib" // database/sql driver "pgx" for goose
	"github.com/pressly/goose/v3"
	"github.com/pressly/goose/v3/lock"

	"github.com/1mishots/mimas/panel/migrations"
)

// ErrSchemaMismatch means the database schema is not the one this panel expects.
var ErrSchemaMismatch = errors.New("database schema version does not match this panel")

// ExpectedVersion is the newest embedded migration.
func ExpectedVersion() (int64, error) {
	entries, err := fs.ReadDir(migrations.FS, ".")
	if err != nil {
		return 0, err
	}
	var newest int64
	for _, entry := range entries {
		prefix, _, ok := strings.Cut(entry.Name(), "_")
		if !ok || !strings.HasSuffix(entry.Name(), ".sql") {
			return 0, fmt.Errorf("unexpected migration file %q", entry.Name())
		}
		version, err := strconv.ParseInt(prefix, 10, 64)
		if err != nil || version < 1 {
			return 0, fmt.Errorf("migration %q has no positive version", entry.Name())
		}
		newest = max(newest, version)
	}
	if newest == 0 {
		return 0, errors.New("no embedded migrations")
	}
	return newest, nil
}

func provider(db *sql.DB) (*goose.Provider, error) {
	locker, err := lock.NewPostgresSessionLocker()
	if err != nil {
		return nil, err
	}
	return goose.NewProvider(goose.DialectPostgres, db, migrations.FS, goose.WithSessionLocker(locker))
}

func withProvider(ctx context.Context, url string, run func(*goose.Provider) error) error {
	db, err := sql.Open("pgx", url)
	if err != nil {
		return errors.New("database URL is invalid")
	}
	defer db.Close()
	if err := db.PingContext(ctx); err != nil {
		return errors.New("database is unreachable or refused the connection")
	}
	p, err := provider(db)
	if err != nil {
		return fmt.Errorf("migrations: %w", err)
	}
	return run(p)
}

// Migrate applies pending migrations and returns their versions.
func Migrate(ctx context.Context, url string) ([]int64, error) {
	var applied []int64
	err := withProvider(ctx, url, func(p *goose.Provider) error {
		results, err := p.Up(ctx)
		for _, r := range results {
			applied = append(applied, r.Source.Version)
		}
		if err != nil {
			return fmt.Errorf("migrate: %w", err)
		}
		return nil
	})
	return applied, err
}

// CheckVersion refuses a database whose schema is not exactly the expected one.
func CheckVersion(ctx context.Context, pool *pgxpool.Pool) error {
	expected, err := ExpectedVersion()
	if err != nil {
		return err
	}
	var current int64
	err = pool.QueryRow(ctx, `SELECT coalesce(max(version_id), 0) FROM public.goose_db_version WHERE is_applied`).Scan(&current)
	var pgErr *pgconn.PgError
	if errors.As(err, &pgErr) && pgErr.Code == "42P01" { // undefined_table
		return fmt.Errorf("%w: database is not migrated; run `mimas-panel migrate`", ErrSchemaMismatch)
	}
	if err != nil {
		return errors.New("database schema version could not be read")
	}
	if current != expected {
		return fmt.Errorf("%w: database schema is at version %d, this panel expects %d; run `mimas-panel migrate` or use the matching panel",
			ErrSchemaMismatch, current, expected)
	}
	return nil
}
