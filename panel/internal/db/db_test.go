package db

import (
	"context"
	"os"
	"testing"
	"time"
)

// testDatabaseURL returns the integration database; CI sets
// MIMAS_TEST_DATABASE_REQUIRED=1 so a missing database fails instead of skipping.
func testDatabaseURL(t *testing.T) string {
	t.Helper()
	url := os.Getenv("MIMAS_TEST_DATABASE_URL")
	if url == "" {
		if os.Getenv("MIMAS_TEST_DATABASE_REQUIRED") == "1" {
			t.Fatal("MIMAS_TEST_DATABASE_URL is required in this run")
		}
		t.Skip("set MIMAS_TEST_DATABASE_URL to run PostgreSQL integration tests")
	}
	return url
}

func TestOpenConnectsToPostgreSQL18(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	pool, err := Open(ctx, testDatabaseURL(t))
	if err != nil {
		t.Fatal(err)
	}
	defer pool.Close()
	if err := pool.Ping(ctx); err != nil {
		t.Fatal(err)
	}
	if err := RequireServerVersion(ctx, pool); err != nil {
		t.Fatal(err)
	}
}

func TestOpenRefusesAnUnreachableDatabaseWithoutLeakingTheURL(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	_, err := Open(ctx, "postgres://mimas:s3cret-value@127.0.0.1:1/mimas?sslmode=disable&connect_timeout=2")
	if err == nil {
		t.Fatal("unreachable database accepted")
	}
	for _, detail := range []string{"s3cret-value", "mimas", "127.0.0.1"} {
		if contains(err.Error(), detail) {
			t.Fatalf("error leaks connection details (%s): %v", detail, err)
		}
	}
}

func TestServerVersionBelowMinimumIsRefused(t *testing.T) {
	if err := checkVersion(170005); err == nil {
		t.Fatal("PostgreSQL 17 accepted")
	}
	if err := checkVersion(MinServerVersion); err != nil {
		t.Fatal(err)
	}
}

func contains(s, sub string) bool {
	for i := 0; i+len(sub) <= len(s); i++ {
		if s[i:i+len(sub)] == sub {
			return true
		}
	}
	return false
}
