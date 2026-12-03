package lease

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"regexp"
	"time"
)

var (
	ErrInvalidState = errors.New("lease: invalid lease store, identity or argument")
	ErrIdentity     = errors.New("lease: store belongs to another node or control epoch")
	ErrEngine       = errors.New("lease: engine instance is not the one bound to the store")
	ErrStale        = errors.New("lease: older entitlement version than the stored lease")
	ErrFull         = errors.New("lease: store has no room for another lease")
)

// MaxLeases bounds the store (one lease per user).
const MaxLeases = 1024

var (
	nodeIDPattern = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
	enginePattern = regexp.MustCompile(`^[0-9A-Za-z_.-]{1,64}$`)
)

// Identity binds a store to one node and one control epoch. There is no
// API to change the epoch: that belongs to the signed recovery protocol.
type Identity struct {
	NodeID string
	Epoch  int64
}

func (id Identity) valid() bool { return nodeIDPattern.MatchString(id.NodeID) && id.Epoch > 0 }

// EngineLeases are the deadlines for one engine instance on one boot
// clock, the content of the lease file the maintained Xray enforces
// (ADR-0010). Expired users are absent.
type EngineLeases struct {
	Engine       string
	BootID       string
	NotAfterBoot map[string]time.Duration
}

type state struct {
	Identity Identity
	Engine   string // current engine instance; "" before the first one
	Leases   map[string]Lease
}

func (v state) validate() error {
	if !v.Identity.valid() || (v.Engine != "" && !enginePattern.MatchString(v.Engine)) || v.Leases == nil || len(v.Leases) > MaxLeases {
		return ErrInvalidState
	}
	for user, l := range v.Leases {
		if user != l.User || !validUser(user) || !l.valid() {
			return ErrInvalidState
		}
	}
	return nil
}

// Store keeps leases durably in the pinned SQLite (ADR-0012): one private
// file, WAL, synchronous=FULL, every change under BEGIN IMMEDIATE.
type Store struct {
	db       *sql.DB
	identity Identity
	maxTTL   time.Duration
	limit    int
	commit   func(*sql.Tx) error // tests inject failed and ambiguous commits
}

// Create initializes a new private directory. It never resets existing
// state; a failed initialization is left for inspection.
func Create(ctx context.Context, dir string, id Identity, maxTTL time.Duration) (*Store, error) {
	if !id.valid() || maxTTL <= 0 {
		return nil, ErrInvalidState
	}
	dir, err := filepath.Abs(dir)
	if err != nil {
		return nil, err
	}
	if err := os.Mkdir(dir, 0o700); err != nil {
		return nil, err
	}
	path := filepath.Join(dir, databaseName)
	f, err := os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o600)
	if err != nil {
		return nil, err
	}
	if err := f.Close(); err != nil {
		return nil, err
	}
	db, err := connect(path, "rw")
	if err != nil {
		return nil, err
	}
	s := &Store{db: db, identity: id, maxTTL: maxTTL, limit: MaxLeases, commit: (*sql.Tx).Commit}
	err = s.write(ctx, func(tx *sql.Tx) error {
		if _, err := tx.ExecContext(ctx, schema); err != nil {
			return err
		}
		return save(ctx, tx, state{Identity: id, Leases: map[string]Lease{}})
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

// Open requires existing, recognized state of this node and epoch. Missing
// or damaged state never becomes an empty store.
func Open(ctx context.Context, dir string, id Identity, maxTTL time.Duration) (*Store, error) {
	if !id.valid() || maxTTL <= 0 {
		return nil, ErrInvalidState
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
	if err := inspect(ctx, path); err != nil {
		return nil, err
	}
	db, err := connect(path, "rw")
	if err != nil {
		return nil, err
	}
	err = verifySettings(ctx, db)
	var v state
	if err == nil {
		v, err = load(ctx, db)
	}
	if err == nil && v.Identity != id {
		err = ErrIdentity
	}
	if err != nil {
		_ = db.Close()
		return nil, err
	}
	return &Store{db: db, identity: id, maxTTL: maxTTL, limit: MaxLeases, commit: (*sql.Tx).Commit}, nil
}

func (s *Store) Close() error { return s.db.Close() }

type querier interface {
	QueryRowContext(context.Context, string, ...any) *sql.Row
}

func load(ctx context.Context, q querier) (state, error) {
	var data string
	if err := q.QueryRowContext(ctx, `SELECT data FROM leases WHERE singleton=1`).Scan(&data); err != nil {
		return state{}, err
	}
	var v state
	if err := json.Unmarshal([]byte(data), &v); err != nil {
		return state{}, ErrInvalidState
	}
	if err := v.validate(); err != nil {
		return state{}, err
	}
	return v, nil
}

func save(ctx context.Context, tx *sql.Tx, v state) error {
	if err := v.validate(); err != nil {
		return err
	}
	data, err := json.Marshal(v)
	if err != nil {
		return err
	}
	if len(data) > maxData {
		return ErrFull
	}
	_, err = tx.ExecContext(ctx, `INSERT INTO leases VALUES (1,?) ON CONFLICT(singleton) DO UPDATE SET data=excluded.data`, string(data))
	return err
}

func (s *Store) write(ctx context.Context, work func(*sql.Tx) error) error {
	tx, err := s.db.BeginTx(ctx, nil) // _txlock=immediate, across handles and processes
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if err := work(tx); err != nil {
		return err
	}
	return s.commit(tx)
}

// change reads the last committed state under the write lock, so no cache
// outlives a rollback or another handle's write.
func (s *Store) change(ctx context.Context, f func(*state) (bool, error)) error {
	return s.write(ctx, func(tx *sql.Tx) error {
		v, err := load(ctx, tx)
		if err != nil {
			return err
		}
		if v.Identity != s.identity {
			return ErrIdentity
		}
		changed, err := f(&v)
		if err != nil || !changed {
			return err
		}
		return save(ctx, tx, v)
	})
}

// BindEngine durably records the engine instance that leases are rendered
// for, before that instance may start. Repeating the current one is a no-op.
func (s *Store) BindEngine(ctx context.Context, engine string) error {
	if !enginePattern.MatchString(engine) {
		return ErrInvalidState
	}
	return s.change(ctx, func(v *state) (bool, error) {
		if v.Engine == engine {
			return false, nil
		}
		v.Engine = engine
		return true, nil
	})
}

// Install accepts a grant from the panel (see Accept) and stores it. The
// lease is returned only after its commit succeeded; an older entitlement
// version than the stored one is refused.
func (s *Store) Install(ctx context.Context, g Grant, now Clock) (Lease, error) {
	l, err := Accept(g, s.maxTTL, now)
	if err != nil {
		return Lease{}, err
	}
	err = s.change(ctx, func(v *state) (bool, error) {
		old, ok := v.Leases[l.User]
		if ok && l.Version < old.Version {
			return false, ErrStale
		}
		if !ok && len(v.Leases) >= s.limit {
			return false, ErrFull
		}
		v.Leases[l.User] = l
		return true, nil
	})
	if err != nil {
		return Lease{}, err
	}
	return l, nil
}

// Lease returns the stored lease of one user.
func (s *Store) Lease(ctx context.Context, user string) (Lease, bool, error) {
	v, err := load(ctx, s.db)
	if err != nil {
		return Lease{}, false, err
	}
	l, ok := v.Leases[user]
	return l, ok, nil
}

// EngineLeases returns the deadlines for the bound engine instance on the
// current boot clock. Leases from an earlier boot that are still usable on
// the synchronized wall clock are first rebound to this boot (Rebind) and
// stored; deadlines are returned only after that commit succeeded. Without
// a usable clock nothing is rebound and those users get no deadline.
func (s *Store) EngineLeases(ctx context.Context, engine string, now Clock) (EngineLeases, error) {
	if now.BootID == "" {
		return EngineLeases{}, ErrClockUntrusted
	}
	users := map[string]time.Duration{}
	err := s.change(ctx, func(v *state) (bool, error) {
		if v.Engine == "" || v.Engine != engine {
			return false, ErrEngine
		}
		changed := false
		for user, l := range v.Leases {
			if r, ok := l.Rebind(now); ok {
				v.Leases[user], l, changed = r, r, true
			}
			if d, ok := l.EngineDeadline(now); ok {
				users[user] = d
			}
		}
		return changed, nil
	})
	if err != nil {
		return EngineLeases{}, err
	}
	return EngineLeases{Engine: engine, BootID: now.BootID, NotAfterBoot: users}, nil
}
