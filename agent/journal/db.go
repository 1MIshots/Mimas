package journal

import (
	"context"
	"database/sql"
	"fmt"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"runtime"

	_ "modernc.org/sqlite"
)

const databaseName = "commands.sqlite3"
const applicationID = 0x4d494d41
const schemaVersion = 1

const schema = `
CREATE TABLE metadata (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1),
 node_id TEXT NOT NULL,
 epoch INTEGER NOT NULL CHECK(epoch>0),
 high_water INTEGER NOT NULL CHECK(high_water>=0),
 floor INTEGER NOT NULL CHECK(floor>0 AND floor-1<=high_water)
) STRICT;
CREATE TABLE commands (
 seq INTEGER PRIMARY KEY CHECK(seq>0),
 id TEXT NOT NULL UNIQUE,
 kind TEXT NOT NULL,
 payload_hash BLOB NOT NULL CHECK(length(payload_hash)=32),
 deadline INTEGER NOT NULL CHECK(deadline>0),
 state TEXT NOT NULL CHECK(state IN ('needs_check','applied','failed')),
 reason TEXT NOT NULL CHECK(length(reason)<=512),
 confirmed INTEGER NOT NULL DEFAULT 0 CHECK(confirmed IN (0,1)),
 CHECK(state<>'needs_check' OR reason='')
) STRICT;
PRAGMA application_id=1296649537;
PRAGMA user_version=1;
`

var nodeIDPattern = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)

// Store owns a bounded pool. Every replacement SQLite connection gets the
// same durability settings from the DSN; a cancelled connection cannot
// silently downgrade synchronous or transaction locking mode.
type Store struct {
	db         *sql.DB
	identity   Identity
	commit     func(*sql.Tx) error // tests also exercise an ambiguous commit error
	afterBegin func()              // tests observe the real SQLite lock boundary
}

func validIdentity(id Identity) bool { return nodeIDPattern.MatchString(id.NodeID) && id.Epoch > 0 }

// Create initializes a new private directory. It never resets an existing
// directory or journal. A failed initialization is left for inspection.
func Create(ctx context.Context, dir string, id Identity) (*Store, error) {
	if !validIdentity(id) {
		return nil, ErrInvalid
	}
	dir, err := filepath.Abs(dir)
	if err != nil {
		return nil, err
	}
	if err := os.Mkdir(dir, 0o700); err != nil {
		return nil, err
	}
	f, err := os.OpenFile(filepath.Join(dir, databaseName), os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o600)
	if err != nil {
		return nil, err
	}
	if err := f.Close(); err != nil {
		return nil, err
	}
	db, err := connect(filepath.Join(dir, databaseName), true)
	if err != nil {
		return nil, err
	}
	s := &Store{db: db, identity: id, commit: (*sql.Tx).Commit}
	err = s.write(ctx, func(tx *sql.Tx) error {
		if _, err := tx.ExecContext(ctx, schema); err != nil {
			return err
		}
		_, err := tx.ExecContext(ctx, `INSERT INTO metadata VALUES (1,?,?,0,1)`, id.NodeID, id.Epoch)
		return err
	})
	if err == nil {
		err = verifySettings(ctx, db)
	}
	if err == nil {
		err = syncDirectory(dir)
	}
	if err == nil {
		err = syncDirectory(filepath.Dir(dir))
	}
	if err != nil {
		_ = db.Close()
		return nil, err
	}
	return s, nil
}

// Open requires existing, recognized state for this exact node and epoch.
// Missing or damaged state never becomes a new empty journal: doing so
// would erase the durable replay barrier.
func Open(ctx context.Context, dir string, id Identity) (*Store, error) {
	if !validIdentity(id) {
		return nil, ErrInvalid
	}
	dir, err := filepath.Abs(dir)
	if err != nil {
		return nil, err
	}
	if err := privatePath(dir, true); err != nil {
		return nil, err
	}
	path := filepath.Join(dir, databaseName)
	if err := privatePath(path, false); err != nil {
		return nil, err
	}
	for _, suffix := range []string{"-wal", "-shm"} {
		if _, err := os.Lstat(path + suffix); !os.IsNotExist(err) {
			if err := privatePath(path+suffix, false); err != nil {
				return nil, err
			}
		}
	}
	// Inspect read-only before setting persistent PRAGMAs: closing a
	// read-write connection would checkpoint a crash-left WAL into the file
	// and delete it even when the file is then refused.
	inspect, err := connect(path, false)
	if err != nil {
		return nil, err
	}
	var app, version int
	err = inspect.QueryRowContext(ctx, `PRAGMA application_id`).Scan(&app)
	if err == nil {
		err = inspect.QueryRowContext(ctx, `PRAGMA user_version`).Scan(&version)
	}
	var integrity string
	if err == nil {
		err = inspect.QueryRowContext(ctx, `PRAGMA quick_check`).Scan(&integrity)
	}
	_ = inspect.Close()
	if err != nil {
		return nil, err
	}
	if app != applicationID || version != schemaVersion || integrity != "ok" {
		return nil, ErrInvalid
	}
	db, err := connect(path, true)
	if err != nil {
		return nil, err
	}
	s := &Store{db: db, identity: id, commit: (*sql.Tx).Commit}
	if err := verifySettings(ctx, db); err != nil {
		_ = db.Close()
		return nil, err
	}
	stats, err := s.Stats(ctx)
	if err != nil {
		_ = db.Close()
		return nil, err
	}
	if stats.Identity != id {
		_ = db.Close()
		return nil, ErrIdentity
	}
	return s, nil
}

func privatePath(path string, directory bool) error {
	info, err := os.Lstat(path)
	if err != nil {
		return err
	}
	if info.Mode()&os.ModeSymlink != 0 || info.IsDir() != directory || (!directory && !info.Mode().IsRegular()) {
		return fmt.Errorf("%w: journal paths must be regular files in a private directory", ErrInvalid)
	}
	if runtime.GOOS != "windows" && info.Mode().Perm()&0o077 != 0 {
		return fmt.Errorf("%w: journal path is not private", ErrInvalid)
	}
	return nil
}

func syncDirectory(path string) error {
	if runtime.GOOS == "windows" {
		return nil
	} // Windows ACL/power-loss acceptance is not claimed.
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

func connect(path string, configured bool) (*sql.DB, error) {
	uri := filepath.ToSlash(path)
	if filepath.VolumeName(path) != "" {
		uri = "/" + uri
	}
	u := url.URL{Scheme: "file", Path: uri}
	q := url.Values{"mode": {"ro"}} // an inspection never writes
	if configured {
		q.Set("mode", "rw")
		q.Set("_txlock", "immediate")
		for _, pragma := range []string{"busy_timeout(5000)", "journal_mode(WAL)", "synchronous(FULL)", "foreign_keys(ON)",
			"wal_autocheckpoint(256)", "journal_size_limit(1048576)", "max_page_count(4096)"} {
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
		return fmt.Errorf("%w: journal requires WAL", ErrInvalid)
	}
	for pragma, want := range map[string]int{"synchronous": 2, "foreign_keys": 1, "wal_autocheckpoint": 256,
		"journal_size_limit": 1048576, "max_page_count": 4096, "page_size": 4096} {
		var value int
		if err := db.QueryRowContext(ctx, "PRAGMA "+pragma).Scan(&value); err != nil {
			return err
		}
		if value != want {
			return fmt.Errorf("%w: journal setting %s", ErrInvalid, pragma)
		}
	}
	return nil
}

func (s *Store) Close() error { return s.db.Close() }

func (s *Store) write(ctx context.Context, work func(*sql.Tx) error) error {
	tx, err := s.db.BeginTx(ctx, nil) // _txlock=immediate, across handles/processes too
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if s.afterBegin != nil {
		s.afterBegin()
	}
	if err := work(tx); err != nil {
		return err
	}
	return s.commit(tx)
}
