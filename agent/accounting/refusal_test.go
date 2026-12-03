package accounting

import (
	"bytes"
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

// A v1 agent that died (SIGKILL, power loss) leaves committed frames in its
// WAL. The refusal must leave that file and WAL exactly as found (review of
// #47): a read-write inspection would checkpoint the WAL on close and
// delete it before refusing. The clean-close test above cannot see this.
func TestRefusedStateWithPendingWALIsLeftUnchanged(t *testing.T) {
	for name, pragma := range map[string]string{
		"format v1":           `PRAGMA user_version=1`,
		"foreign application": `PRAGMA application_id=7`,
	} {
		t.Run(name, func(t *testing.T) {
			s, dir, r := fixture(t, 8)
			record(t, s, r, map[string]Counters{right: {Up: 10, Down: 20}})
			if _, err := s.db.Exec(pragma); err != nil {
				t.Fatal(err)
			}
			crashed := crashCopy(t, dir)
			mainBefore, walBefore, ok := databaseFiles(t, crashed)
			if !ok || len(walBefore) == 0 {
				t.Fatal("setup: the copy has no WAL frames")
			}
			if _, err := Open(ctx, crashed, identity); !errors.Is(err, ErrInvalid) {
				t.Fatalf("not refused: %v", err)
			}
			if info, err := os.Lstat(filepath.Join(crashed, databaseName) + "-shm"); err == nil &&
				runtime.GOOS != "windows" && info.Mode().Perm()&0o077 != 0 {
				t.Fatalf("the inspection left a shared-memory file open to others: %v", info.Mode())
			}
			mainAfter, walAfter, walExists := databaseFiles(t, crashed)
			if !bytes.Equal(mainBefore, mainAfter) || !walExists || !bytes.Equal(walBefore, walAfter) {
				t.Fatalf("the refused state was changed: main %d -> %d bytes (equal %v), WAL %d -> %d bytes (still there %v)",
					len(mainBefore), len(mainAfter), bytes.Equal(mainBefore, mainAfter), len(walBefore), len(walAfter), walExists)
			}
		})
	}
}

// The same crash leftovers of current state still open and keep the batch.
func TestRecognizedStateWithPendingWALOpensWithItsBatches(t *testing.T) {
	s, dir, r := fixture(t, 8)
	record(t, s, r, map[string]Counters{right: {Up: 10, Down: 20}})
	reopened, err := Open(ctx, crashCopy(t, dir), identity)
	check(t, err)
	defer reopened.Close()
	if b := pending(t, reopened).Batches; len(b) != 1 || b[0].Seq != 1 || b[0].Up != 10 || b[0].Down != 20 {
		t.Fatalf("after the crash: %+v", b)
	}
}
