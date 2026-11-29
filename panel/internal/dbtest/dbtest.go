// Package dbtest creates disposable PostgreSQL databases for integration
// tests. It is test support only and is never used by the panel binary.
//
// MIMAS_TEST_DATABASE_URL points at a server where the role may CREATE
// DATABASE. With MIMAS_TEST_DATABASE_REQUIRED=1 (CI) a missing URL fails the
// test instead of skipping it.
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

// FreshDatabase creates an empty database dropped at cleanup and returns
// its URL. Every test gets its own database, so tests never share schema.
func FreshDatabase(t testing.TB) string {
	t.Helper()
	admin := AdminURL(t)
	suffix := make([]byte, 6)
	if _, err := rand.Read(suffix); err != nil {
		t.Fatal(err)
	}
	name := "mimas_test_" + hex.EncodeToString(suffix)
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	conn, err := pgx.Connect(ctx, admin)
	if err != nil {
		t.Fatalf("connect to the integration server: %v", err)
	}
	defer conn.Close(ctx)
	if _, err := conn.Exec(ctx, "CREATE DATABASE "+pgx.Identifier{name}.Sanitize()); err != nil {
		t.Fatalf("create test database: %v", err)
	}
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer cancel()
		conn, err := pgx.Connect(ctx, admin)
		if err != nil {
			t.Errorf("drop test database: %v", err)
			return
		}
		defer conn.Close(ctx)
		if _, err := conn.Exec(ctx, "DROP DATABASE IF EXISTS "+pgx.Identifier{name}.Sanitize()+" WITH (FORCE)"); err != nil {
			t.Errorf("drop test database: %v", err)
		}
	})
	parsed, err := url.Parse(admin)
	if err != nil {
		t.Fatal(err)
	}
	parsed.Path = "/" + name
	return parsed.String()
}
