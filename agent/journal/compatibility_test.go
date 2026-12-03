package journal

import (
	"context"
	"database/sql"
	"testing"
	"testing/fstest"

	"github.com/pressly/goose/v3"
)

// The module already uses goose. Its indirect libc requirement differs
// from SQLite's pin, so the version-specific replacement must also leave
// goose's SQLite migration path working with the chosen driver bundle.
func TestGooseWorksWithThePinnedSQLiteBundle(t *testing.T) {
	db, err := sql.Open("sqlite", ":memory:")
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	db.SetMaxOpenConns(1)
	files := fstest.MapFS{"00001_check.sql": {Data: []byte("-- +goose Up\nCREATE TABLE compatibility(value INTEGER NOT NULL);\nINSERT INTO compatibility VALUES(42);\n-- +goose Down\nDROP TABLE compatibility;\n")}}
	p, err := goose.NewProvider(goose.DialectSQLite3, db, files)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := p.Up(context.Background()); err != nil {
		t.Fatal(err)
	}
	var value int
	if err := db.QueryRow("SELECT value FROM compatibility").Scan(&value); err != nil || value != 42 {
		t.Fatalf("migration value: %d %v", value, err)
	}
}
