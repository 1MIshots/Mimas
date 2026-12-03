package lease

import (
	"bytes"
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"testing"
	"time"
)

// crashCopy copies the main file and its WAL while the writer still holds
// them open: the files a SIGKILL before any checkpoint leaves behind.
func crashCopy(t *testing.T, from string) string {
	t.Helper()
	to := filepath.Join(t.TempDir(), "crashed")
	check(t, os.Mkdir(to, 0o700))
	for _, suffix := range []string{"", "-wal"} {
		data, err := os.ReadFile(filepath.Join(from, databaseName) + suffix)
		check(t, err)
		check(t, os.WriteFile(filepath.Join(to, databaseName)+suffix, data, 0o600))
	}
	return to
}

func databaseFiles(t *testing.T, dir string) (main, wal []byte, walExists bool) {
	t.Helper()
	main, err := os.ReadFile(filepath.Join(dir, databaseName))
	check(t, err)
	wal, err = os.ReadFile(filepath.Join(dir, databaseName) + "-wal")
	if err != nil && !os.IsNotExist(err) {
		t.Fatal(err)
	}
	return main, wal, err == nil
}

// A refused file with committed WAL frames (left by SIGKILL or power loss)
// stays exactly as found: a read-write inspection would checkpoint the WAL
// on close and delete it before refusing.
func TestRefusedStoreWithPendingWALIsLeftUnchanged(t *testing.T) {
	for name, pragma := range map[string]string{
		"unknown version":     `PRAGMA user_version=2`,
		"foreign application": `PRAGMA application_id=7`,
	} {
		t.Run(name, func(t *testing.T) {
			s, dir := newStore(t)
			_, err := s.Install(ctx, grant(ttl), receipt)
			check(t, err)
			_, err = s.db.Exec(pragma)
			check(t, err)
			crashed := crashCopy(t, dir)
			mainBefore, walBefore, ok := databaseFiles(t, crashed)
			if !ok || len(walBefore) == 0 {
				t.Fatal("setup: the copy has no WAL frames")
			}
			if _, err := Open(ctx, crashed, node, maxTTL); !errors.Is(err, ErrInvalidState) {
				t.Fatalf("not refused: %v", err)
			}
			if info, err := os.Lstat(filepath.Join(crashed, databaseName) + "-shm"); err == nil &&
				runtime.GOOS != "windows" && info.Mode().Perm()&0o077 != 0 {
				t.Fatalf("the inspection left a shared-memory file open to others: %v", info.Mode())
			}
			mainAfter, walAfter, walExists := databaseFiles(t, crashed)
			if !bytes.Equal(mainBefore, mainAfter) || !walExists || !bytes.Equal(walBefore, walAfter) {
				t.Fatalf("the refused store was changed: main equal %v, WAL %d -> %d bytes (still there %v)",
					bytes.Equal(mainBefore, mainAfter), len(walBefore), len(walAfter), walExists)
			}
		})
	}
}

// The same crash leftovers of a recognized store open with their lease.
func TestRecognizedStoreWithPendingWALOpensWithItsLease(t *testing.T) {
	s, dir := newStore(t)
	l, err := s.Install(ctx, grant(ttl), receipt)
	check(t, err)
	r, err := Open(ctx, crashCopy(t, dir), node, maxTTL)
	check(t, err)
	defer r.Close()
	if got := stored(t, r, "alice"); got != l {
		t.Fatalf("after the crash %+v, want %+v", got, l)
	}
}

// Every change re-reads the stored identity under the write lock: a file
// replaced under an open handle is not written to.
func TestChangeRefusesAnotherIdentityUnderTheHandle(t *testing.T) {
	s, _ := newStore(t)
	_, err := s.db.ExecContext(ctx, `UPDATE leases SET data=json_set(data,'$.Identity.Epoch',5) WHERE singleton=1`)
	check(t, err)
	if _, err := s.Install(ctx, grant(ttl), receipt); !errors.Is(err, ErrIdentity) {
		t.Fatalf("Install into another epoch: %v", err)
	}
	if err := s.BindEngine(ctx, engineA); !errors.Is(err, ErrIdentity) {
		t.Fatalf("BindEngine into another epoch: %v", err)
	}
}

func TestNoDeadlinesForAnUnboundEngineName(t *testing.T) {
	s, _ := newStore(t)
	_, err := s.Install(ctx, grant(ttl), receipt)
	check(t, err)
	if e, err := s.EngineLeases(ctx, "", at(time.Minute, 1000*time.Second+time.Minute, bootA, true)); !errors.Is(err, ErrEngine) || e.NotAfterBoot != nil {
		t.Fatalf("deadlines with no engine bound: %+v %v", e, err)
	}
}
