package lease

import (
	"context"
	"database/sql"
	"fmt"
	"net/url"
	"os"
	"path/filepath"
	"runtime"

	_ "modernc.org/sqlite" // pinned with its libc by ADR-0012
)

const databaseName = "leases.sqlite3"
const applicationID = 0x4d494d4c // "MIML"
const schemaVersion = 1
const maxData = 1 << 20

const schema = `
CREATE TABLE leases (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1),
 data TEXT NOT NULL CHECK(length(data)<=1048576)
) STRICT;
PRAGMA application_id=1296649548;
PRAGMA user_version=1;
`

func privatePath(path string, directory bool) error {
	info, err := os.Lstat(path)
	if err != nil {
		return err
	}
	if info.Mode()&os.ModeSymlink != 0 || info.IsDir() != directory || (!directory && !info.Mode().IsRegular()) {
		return fmt.Errorf("%w: lease store paths must be regular files in a private directory", ErrInvalidState)
	}
	if runtime.GOOS != "windows" && info.Mode().Perm()&0o077 != 0 {
		return fmt.Errorf("%w: lease store path is not private", ErrInvalidState)
	}
	return nil
}

func syncDirectory(path string) error {
	if runtime.GOOS == "windows" {
		return nil
	} // the agent runs on Linux; Windows durability is not claimed.
	f, err := os.Open(path)
	if err != nil {
		return err
	}
	err = f.Sync()
	if cerr := f.Close(); err == nil {
		err = cerr
	}
	return err
}

// connect opens a bounded pool. Every replacement connection gets the same
// durability settings from the DSN; "ro" connections only inspect.
func connect(path, mode string) (*sql.DB, error) {
	uri := filepath.ToSlash(path)
	if filepath.VolumeName(path) != "" {
		uri = "/" + uri
	}
	u := url.URL{Scheme: "file", Path: uri}
	q := url.Values{"mode": {mode}}
	if mode == "rw" {
		q.Set("_txlock", "immediate")
		for _, pragma := range []string{"busy_timeout(5000)", "journal_mode(WAL)", "synchronous(FULL)",
			"wal_autocheckpoint(256)", "journal_size_limit(1048576)", "max_page_count(1024)"} {
			q.Add("_pragma", pragma)
		}
	}
	u.RawQuery = q.Encode()
	db, err := sql.Open("sqlite", u.String())
	if err != nil {
		return nil, err
	}
	db.SetMaxOpenConns(1)
	db.SetMaxIdleConns(1)
	return db, nil
}

func verifySettings(ctx context.Context, db *sql.DB) error {
	var mode string
	if err := db.QueryRowContext(ctx, `PRAGMA journal_mode`).Scan(&mode); err != nil {
		return err
	}
	if mode != "wal" {
		return fmt.Errorf("%w: lease store requires WAL", ErrInvalidState)
	}
	for pragma, want := range map[string]int{"synchronous": 2, "wal_autocheckpoint": 256,
		"journal_size_limit": 1048576, "max_page_count": 1024, "page_size": 4096} {
		var value int
		if err := db.QueryRowContext(ctx, "PRAGMA "+pragma).Scan(&value); err != nil {
			return err
		}
		if value != want {
			return fmt.Errorf("%w: lease store setting %s", ErrInvalidState, pragma)
		}
	}
	return nil
}

// inspect reads the file identity without writing: closing a read-write
// connection would checkpoint a crash-left WAL even into a refused file.
func inspect(ctx context.Context, path string) error {
	db, err := connect(path, "ro")
	if err != nil {
		return err
	}
	defer db.Close()
	var app, version int
	var integrity string
	if err := db.QueryRowContext(ctx, `PRAGMA application_id`).Scan(&app); err != nil {
		return err
	}
	if err := db.QueryRowContext(ctx, `PRAGMA user_version`).Scan(&version); err != nil {
		return err
	}
	if err := db.QueryRowContext(ctx, `PRAGMA quick_check`).Scan(&integrity); err != nil {
		return err
	}
	if app != applicationID || version != schemaVersion || integrity != "ok" {
		return fmt.Errorf("%w: not a lease store of this format", ErrInvalidState)
	}
	return nil
}
