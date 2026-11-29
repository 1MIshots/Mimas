// Package db opens the PostgreSQL connection pool (ADR-0002: PostgreSQL 18,
// pgx v5, no ORM).
package db

import (
	"context"
	"errors"
	"fmt"
	"strconv"

	"github.com/jackc/pgx/v5/pgxpool"
)

// MinServerVersion is PostgreSQL 18.0 (server_version_num).
const MinServerVersion = 180000

// Open creates a pool and checks the connection. Errors never include the
// connection string: it carries the database password.
func Open(ctx context.Context, url string) (*pgxpool.Pool, error) {
	cfg, err := pgxpool.ParseConfig(url)
	if err != nil {
		return nil, errors.New("database URL is invalid")
	}
	pool, err := pgxpool.NewWithConfig(ctx, cfg)
	if err != nil {
		return nil, errors.New("database pool could not be created")
	}
	if err := pool.Ping(ctx); err != nil {
		pool.Close()
		return nil, errors.New("database is unreachable or refused the connection")
	}
	return pool, nil
}

// RequireServerVersion refuses a server older than PostgreSQL 18.
func RequireServerVersion(ctx context.Context, pool *pgxpool.Pool) error {
	var text string
	if err := pool.QueryRow(ctx, "SHOW server_version_num").Scan(&text); err != nil {
		return errors.New("database server version could not be read")
	}
	number, err := strconv.Atoi(text)
	if err != nil {
		return errors.New("database server version is not a number")
	}
	return checkVersion(number)
}

func checkVersion(number int) error {
	if number < MinServerVersion {
		return fmt.Errorf("PostgreSQL %d.%d is older than the required 18 (ADR-0002)", number/10000, number%10000)
	}
	return nil
}
