package journal

import (
	"bytes"
	"context"
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"testing"
)

// crashCopy copies the main file and its WAL while the writer still holds
// them open: the files a SIGKILL before any checkpoint leaves behind.
func crashCopy(t *testing.T, from string) string {
	t.Helper()
	to := filepath.Join(t.TempDir(), "crashed")
	if err := os.Mkdir(to, 0o700); err != nil {
		t.Fatal(err)
	}
	for _, suffix := range []string{"", "-wal"} {
		data, err := os.ReadFile(filepath.Join(from, databaseName) + suffix)
		if err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(to, databaseName)+suffix, data, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	return to
}

func databaseFiles(t *testing.T, dir string) (main, wal []byte, walExists bool) {
	t.Helper()
	main, err := os.ReadFile(filepath.Join(dir, databaseName))
	if err != nil {
		t.Fatal(err)
	}
	wal, err = os.ReadFile(filepath.Join(dir, databaseName) + "-wal")
	if err != nil && !os.IsNotExist(err) {
		t.Fatal(err)
	}
	return main, wal, err == nil
}

// A refused journal stays exactly as found, including committed frames
// still in its WAL after a crash (review of #46). Closing a read-write
// inspection connection would checkpoint the WAL into the main file and
// delete it: an older binary would change a newer journal it refuses.
func TestRefusedJournalWithPendingWALIsLeftUnchanged(t *testing.T) {
	for name, pragma := range map[string]string{
		"unknown format version": `PRAGMA user_version=2`,
		"foreign application":    `PRAGMA application_id=7`,
	} {
		t.Run(name, func(t *testing.T) {
			ctx := context.Background()
			dir := filepath.Join(t.TempDir(), "state")
			s, err := Create(ctx, dir, testIdentity)
			if err != nil {
				t.Fatal(err)
			}
			defer s.Close()
			if r, err := s.Prepare(ctx, testCommand(1)); err != nil || r.Permit == nil {
				t.Fatalf("prepare: %v", err)
			}
			if _, err := s.db.Exec(pragma); err != nil {
				t.Fatal(err)
			}
			crashed := crashCopy(t, dir)
			mainBefore, walBefore, ok := databaseFiles(t, crashed)
			if !ok || len(walBefore) == 0 {
				t.Fatal("setup: the copy has no WAL frames")
			}
			if _, err := Open(ctx, crashed, testIdentity); !errors.Is(err, ErrInvalid) {
				t.Fatalf("not refused: %v", err)
			}
			if info, err := os.Lstat(filepath.Join(crashed, databaseName) + "-shm"); err == nil &&
				runtime.GOOS != "windows" && info.Mode().Perm()&0o077 != 0 {
				t.Fatalf("the inspection left a shared-memory file open to others: %v", info.Mode())
			}
			mainAfter, walAfter, walExists := databaseFiles(t, crashed)
			if !bytes.Equal(mainBefore, mainAfter) || !walExists || !bytes.Equal(walBefore, walAfter) {
				t.Fatalf("the refused journal was changed: main %d -> %d bytes (equal %v), WAL %d -> %d bytes (still there %v)",
					len(mainBefore), len(mainAfter), bytes.Equal(mainBefore, mainAfter), len(walBefore), len(walAfter), walExists)
			}
		})
	}
}

// The same crash leftovers of a recognized journal still open normally:
// the read-only inspection sees the committed WAL frames.
func TestRecognizedJournalWithPendingWALOpensWithItsIntent(t *testing.T) {
	ctx := context.Background()
	dir := filepath.Join(t.TempDir(), "state")
	s, err := Create(ctx, dir, testIdentity)
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	c := testCommand(1)
	if r, err := s.Prepare(ctx, c); err != nil || r.Permit == nil {
		t.Fatalf("prepare: %v", err)
	}
	reopened, err := Open(ctx, crashCopy(t, dir), testIdentity)
	if err != nil {
		t.Fatal(err)
	}
	defer reopened.Close()
	if r, err := reopened.Prepare(ctx, c); err != nil || r.Permit != nil || r.State != NeedsCheck {
		t.Fatalf("the committed intent after the crash: %+v %v", r, err)
	}
}
