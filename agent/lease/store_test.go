package lease

import (
	"context"
	"database/sql"
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"testing"
	"time"
)

var (
	ctx     = context.Background()
	node    = Identity{NodeID: "33333333-3333-4333-8333-333333333333", Epoch: 4}
	engineA = "engine-run-a"
	engineB = "engine-run-b"
)

func check(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func newStore(t *testing.T) (*Store, string) {
	t.Helper()
	dir := filepath.Join(t.TempDir(), "leases")
	s, err := Create(ctx, dir, node, maxTTL)
	check(t, err)
	t.Cleanup(func() { s.Close() })
	return s, dir
}

func reopen(t *testing.T, s *Store, dir string) *Store {
	t.Helper()
	check(t, s.Close())
	r, err := Open(ctx, dir, node, maxTTL)
	check(t, err)
	t.Cleanup(func() { r.Close() })
	return r
}

func stored(t *testing.T, s *Store, user string) Lease {
	t.Helper()
	l, ok, err := s.Lease(ctx, user)
	check(t, err)
	if !ok {
		t.Fatalf("no stored lease for %s", user)
	}
	return l
}

func deadlines(t *testing.T, s *Store, engine string, now Clock) map[string]time.Duration {
	t.Helper()
	e, err := s.EngineLeases(ctx, engine, now)
	check(t, err)
	if e.Engine != engine || e.BootID != now.BootID {
		t.Fatalf("engine leases for %q/%q: %+v", engine, now.BootID, e)
	}
	return e.NotAfterBoot
}

var receipt = at(0, 1000*time.Second, bootA, true)

func TestStoreKeepsLeasesAcrossReopen(t *testing.T) {
	s, dir := newStore(t)
	check(t, s.BindEngine(ctx, engineA))
	l, err := s.Install(ctx, grant(ttl), receipt)
	check(t, err)
	want, err := Accept(grant(ttl), maxTTL, receipt)
	check(t, err)
	if l != want {
		t.Fatalf("installed %+v, want %+v", l, want)
	}
	s = reopen(t, s, dir)
	if got := stored(t, s, "alice"); got != want {
		t.Fatalf("after reopen %+v, want %+v", got, want)
	}
	if _, ok, err := s.Lease(ctx, "bob"); ok || err != nil {
		t.Fatalf("unknown user: %v %v", ok, err)
	}
	d := deadlines(t, s, engineA, at(10*time.Minute, 1000*time.Second+10*time.Minute, bootA, true))
	if len(d) != 1 || d["alice"] != 1000*time.Second+ttl {
		t.Fatalf("deadlines %v", d)
	}
}

func TestStoreIsBoundToNodeEpochAndEngine(t *testing.T) {
	s, dir := newStore(t)
	check(t, s.Close())
	for _, id := range []Identity{
		{NodeID: "44444444-4444-4444-8444-444444444444", Epoch: node.Epoch},
		{NodeID: node.NodeID, Epoch: node.Epoch + 1},
	} {
		if r, err := Open(ctx, dir, id, maxTTL); !errors.Is(err, ErrIdentity) {
			if r != nil {
				r.Close()
			}
			t.Fatalf("Open as %+v: %v", id, err)
		}
	}
	for _, id := range []Identity{{NodeID: "node", Epoch: 1}, {NodeID: node.NodeID}} {
		if _, err := Open(ctx, dir, id, maxTTL); !errors.Is(err, ErrInvalidState) {
			t.Fatalf("Open as %+v: %v", id, err)
		}
	}
	if _, err := Open(ctx, dir, node, 0); !errors.Is(err, ErrInvalidState) {
		t.Fatalf("Open without a TTL limit: %v", err)
	}
	s, err := Open(ctx, dir, node, maxTTL)
	check(t, err)
	defer s.Close()
	_, err = s.Install(ctx, grant(ttl), receipt)
	check(t, err)
	now := at(time.Minute, 1000*time.Second+time.Minute, bootA, true)
	if _, err := s.EngineLeases(ctx, engineA, now); !errors.Is(err, ErrEngine) {
		t.Fatalf("deadlines before any engine is bound: %v", err)
	}
	for _, bad := range []string{"", "engine run", string(make([]byte, 65))} {
		if err := s.BindEngine(ctx, bad); !errors.Is(err, ErrInvalidState) {
			t.Fatalf("BindEngine(%q): %v", bad, err)
		}
	}
	check(t, s.BindEngine(ctx, engineA))
	check(t, s.BindEngine(ctx, engineA)) // repeated after a crash: no change
	deadlines(t, s, engineA, now)
	check(t, s.BindEngine(ctx, engineB))
	if e, err := s.EngineLeases(ctx, engineA, now); !errors.Is(err, ErrEngine) || e.NotAfterBoot != nil {
		t.Fatalf("deadlines for a replaced engine: %+v %v", e, err)
	}
	s2, err := Open(ctx, dir, node, maxTTL)
	check(t, err)
	defer s2.Close()
	deadlines(t, s2, engineB, now)
}

func TestInstallOnlyWhatTheClockAndVersionAllow(t *testing.T) {
	s, dir := newStore(t)
	for _, c := range []struct {
		g    Grant
		now  Clock
		want error
	}{
		{grant(ttl), at(0, 1000*time.Second, bootA, false), ErrClockUntrusted},
		{grant(ttl), at(0, 1000*time.Second, "", true), ErrClockUntrusted},
		{grant(0), receipt, ErrExpired},
		{Grant{User: "alice", Version: 7, TTL: maxTTL + 1, Expires: t0.Add(ttl)}, receipt, ErrInvalidLease},
		{Grant{User: "bad user", Version: 7, TTL: ttl, Expires: t0.Add(ttl)}, receipt, ErrInvalidLease},
	} {
		if l, err := s.Install(ctx, c.g, c.now); !errors.Is(err, c.want) || l != (Lease{}) {
			t.Fatalf("Install(%+v) = %+v, %v; want %v", c.g, l, err, c.want)
		}
	}
	if _, ok, err := s.Lease(ctx, "alice"); ok || err != nil {
		t.Fatalf("a refused lease was stored: %v %v", ok, err)
	}
	_, err := s.Install(ctx, grant(ttl), receipt)
	check(t, err)
	older := grant(ttl)
	older.Version = 6
	if _, err := s.Install(ctx, older, at(time.Minute, 1000*time.Second+time.Minute, bootA, true)); !errors.Is(err, ErrStale) {
		t.Fatalf("older version: %v", err)
	}
	// The panel renews with the same entitlement version.
	renewed, err := s.Install(ctx, Grant{User: "alice", Version: 7, TTL: ttl, Expires: t0.Add(ttl + 30*time.Minute)},
		at(30*time.Minute, 1000*time.Second+30*time.Minute, bootA, true))
	check(t, err)
	s = reopen(t, s, dir)
	if got := stored(t, s, "alice"); got != renewed {
		t.Fatalf("renewal %+v, stored %+v", renewed, got)
	}
}

func TestStoreIsBounded(t *testing.T) {
	s, _ := newStore(t)
	s.limit = 2
	for _, user := range []string{"a", "b"} {
		_, err := s.Install(ctx, Grant{User: user, TTL: ttl, Expires: t0.Add(ttl)}, receipt)
		check(t, err)
	}
	if _, err := s.Install(ctx, Grant{User: "c", TTL: ttl, Expires: t0.Add(ttl)}, receipt); !errors.Is(err, ErrFull) {
		t.Fatalf("third lease: %v", err)
	}
	_, err := s.Install(ctx, Grant{User: "a", Version: 1, TTL: ttl, Expires: t0.Add(ttl)}, receipt)
	check(t, err) // renewing a stored user needs no new room
}

func TestRebootRebindsDurablyBeforeAnyDeadline(t *testing.T) {
	s, dir := newStore(t)
	check(t, s.BindEngine(ctx, engineA))
	_, err := s.Install(ctx, grant(ttl), receipt)
	check(t, err)
	_, err = s.Install(ctx, Grant{User: "bob", Version: 1, TTL: ttl, Expires: t0.Add(10 * time.Minute)}, receipt)
	check(t, err)
	// Reboot 15 minutes after receipt: bob's lease ended, alice has 45 min.
	s = reopen(t, s, dir)
	check(t, s.BindEngine(ctx, engineB))
	now := at(15*time.Minute, 30*time.Second, bootB, true)
	d := deadlines(t, s, engineB, now)
	if len(d) != 1 || d["alice"] != 30*time.Second+45*time.Minute {
		t.Fatalf("deadlines after reboot %v", d)
	}
	s = reopen(t, s, dir)
	alice := stored(t, s, "alice")
	if alice.BootID != bootB || alice.BoundBoot != 30*time.Second || alice.NotAfterBoot != 30*time.Second+45*time.Minute {
		t.Fatalf("rebinding was not stored: %+v", alice)
	}
	// bob's expiry, seen on a synchronized clock, is pinned to this boot.
	if bob := stored(t, s, "bob"); bob.BootID != bootB || bob.NotAfterBoot != 30*time.Second {
		t.Fatalf("expiry was not pinned: %+v", bob)
	}
	// A later setback of the wall clock, synchronized or not, extends nothing.
	for _, synced := range []bool{true, false} {
		d = deadlines(t, s, engineB, at(time.Minute, 30*time.Second+10*time.Minute, bootB, synced))
		if len(d) != 1 || d["alice"] != 30*time.Second+45*time.Minute {
			t.Fatalf("deadlines after setback %v", d)
		}
	}
	d = deadlines(t, s, engineB, at(time.Minute, 30*time.Second+45*time.Minute, bootB, true))
	if len(d) != 0 {
		t.Fatalf("deadlines at the end %v", d)
	}
}

func TestRebootWithoutSynchronizedClockGivesNoDeadline(t *testing.T) {
	s, dir := newStore(t)
	check(t, s.BindEngine(ctx, engineA))
	_, err := s.Install(ctx, grant(ttl), receipt)
	check(t, err)
	s = reopen(t, s, dir)
	for _, now := range []Clock{
		at(15*time.Minute, 30*time.Second, bootB, false),
		at(-time.Minute, 30*time.Second, bootB, true), // behind the receipt
	} {
		d := deadlines(t, s, engineA, now)
		if len(d) != 0 {
			t.Fatalf("deadlines without a usable clock: %v", d)
		}
		if l := stored(t, s, "alice"); l.BootID != bootA {
			t.Fatalf("rebound without a usable clock: %+v", l)
		}
	}
	if _, err := s.EngineLeases(ctx, engineA, at(15*time.Minute, 30*time.Second, "", true)); !errors.Is(err, ErrClockUntrusted) {
		t.Fatalf("unknown boot: %v", err)
	}
	// Once synchronized, the remaining time is still counted from receipt.
	d := deadlines(t, s, engineA, at(20*time.Minute, 300*time.Second, bootB, true))
	if d["alice"] != 300*time.Second+40*time.Minute {
		t.Fatalf("deadline after synchronization %v", d)
	}
}

var errDisk = errors.New("simulated write failure")

func TestFailedWriteGivesNoLeaseAndNoDeadline(t *testing.T) {
	s, dir := newStore(t)
	check(t, s.BindEngine(ctx, engineA))
	s.commit = func(tx *sql.Tx) error { _ = tx.Rollback(); return errDisk }
	if l, err := s.Install(ctx, grant(ttl), receipt); !errors.Is(err, errDisk) || l != (Lease{}) {
		t.Fatalf("Install with a failed write = %+v, %v", l, err)
	}
	if err := s.BindEngine(ctx, engineB); !errors.Is(err, errDisk) {
		t.Fatalf("BindEngine with a failed write: %v", err)
	}
	s.commit = (*sql.Tx).Commit
	if _, ok, err := s.Lease(ctx, "alice"); ok || err != nil {
		t.Fatalf("failed install left a lease: %v %v", ok, err)
	}
	if _, err := s.EngineLeases(ctx, engineB, receipt); !errors.Is(err, ErrEngine) {
		t.Fatalf("failed bind changed the engine: %v", err)
	}
	_, err := s.Install(ctx, grant(ttl), receipt)
	check(t, err)

	// After a reboot the rebinding must be stored before any deadline.
	reboot := at(15*time.Minute, 30*time.Second, bootB, true)
	s.commit = func(tx *sql.Tx) error { _ = tx.Rollback(); return errDisk }
	if e, err := s.EngineLeases(ctx, engineA, reboot); !errors.Is(err, errDisk) || e.NotAfterBoot != nil || e.BootID != "" {
		t.Fatalf("deadlines with a failed rebinding = %+v, %v", e, err)
	}
	s = reopen(t, s, dir)
	if l := stored(t, s, "alice"); l.BootID != bootA {
		t.Fatalf("failed rebinding was stored: %+v", l)
	}

	// Ambiguous: stored, but the caller saw an error. Nothing is returned,
	// and the next call returns the stored deadline, not a later one.
	s.commit = func(tx *sql.Tx) error { check(t, tx.Commit()); return errDisk }
	if e, err := s.EngineLeases(ctx, engineA, reboot); !errors.Is(err, errDisk) || e.NotAfterBoot != nil {
		t.Fatalf("deadlines with an ambiguous commit = %+v, %v", e, err)
	}
	s.commit = (*sql.Tx).Commit
	later := at(15*time.Minute+time.Minute, 30*time.Second+time.Minute, bootB, true)
	later.Wall = t0.Add(time.Minute) // and the wall clock was set back
	if d := deadlines(t, s, engineA, later); d["alice"] != 30*time.Second+45*time.Minute {
		t.Fatalf("deadline after an ambiguous rebinding %v", d)
	}
}

func TestDurableSettingsOnEveryConnection(t *testing.T) {
	s, dir := newStore(t)
	s = reopen(t, s, dir)
	// A replacement connection gets the same settings from the DSN.
	s.db.SetMaxIdleConns(0)
	for range 2 {
		var mode string
		var synchronous int
		check(t, s.db.QueryRowContext(ctx, `PRAGMA journal_mode`).Scan(&mode))
		check(t, s.db.QueryRowContext(ctx, `PRAGMA synchronous`).Scan(&synchronous))
		if mode != "wal" || synchronous != 2 {
			t.Fatalf("journal_mode=%s synchronous=%d", mode, synchronous)
		}
	}
	tx, err := s.db.BeginTx(ctx, nil)
	check(t, err)
	defer tx.Rollback()
	other, err := Open(ctx, dir, node, maxTTL)
	check(t, err)
	defer other.Close()
	timed, cancel := context.WithTimeout(ctx, 200*time.Millisecond)
	defer cancel()
	// BEGIN IMMEDIATE: a second writer waits even before the first writes.
	other.db.ExecContext(ctx, `PRAGMA busy_timeout=0`)
	if err := other.BindEngine(timed, engineA); err == nil {
		t.Fatal("second writer did not wait for the write lock")
	}
}

func TestUnsafeOrForeignStateNeverOpens(t *testing.T) {
	_, dir := newStore(t)
	if _, err := Create(ctx, dir, node, maxTTL); err == nil {
		t.Fatal("Create reused an existing directory")
	}
	if _, err := Open(ctx, filepath.Join(t.TempDir(), "missing"), node, maxTTL); err == nil {
		t.Fatal("missing state opened")
	}
	path := filepath.Join(dir, databaseName)
	if runtime.GOOS != "windows" {
		check(t, os.Chmod(path, 0o644))
		if _, err := Open(ctx, dir, node, maxTTL); !errors.Is(err, ErrInvalidState) {
			t.Fatalf("readable by others: %v", err)
		}
		check(t, os.Chmod(path, 0o600))
		link := filepath.Join(t.TempDir(), "link")
		check(t, os.Symlink(dir, link))
		if _, err := Open(ctx, link, node, maxTTL); !errors.Is(err, ErrInvalidState) {
			t.Fatalf("symlinked directory: %v", err)
		}
	}
	for name, change := range map[string]string{
		"foreign application":  `PRAGMA application_id=1`,
		"unknown version":      `PRAGMA user_version=99`,
		"invalid stored lease": `UPDATE leases SET data=json_set(data,'$.Leases.alice',json('{"user":"alice"}')) WHERE singleton=1`,
		"not JSON":             `UPDATE leases SET data='{' WHERE singleton=1`,
		"lease under another user": `UPDATE leases SET data=json_set(json_remove(data,'$.Leases.alice'),'$.Leases.bob',` +
			`json_extract(data,'$.Leases.alice')) WHERE singleton=1`,
		"bad engine": `UPDATE leases SET data=json_set(data,'$.Engine','a b') WHERE singleton=1`,
	} {
		t.Run(name, func(t *testing.T) {
			s, dir := newStore(t)
			_, err := s.Install(ctx, grant(ttl), receipt)
			check(t, err)
			_, err = s.db.ExecContext(ctx, change)
			check(t, err)
			check(t, s.Close())
			if r, err := Open(ctx, dir, node, maxTTL); !errors.Is(err, ErrInvalidState) {
				if r != nil {
					r.Close()
				}
				t.Fatalf("Open: %v", err)
			}
		})
	}
}
