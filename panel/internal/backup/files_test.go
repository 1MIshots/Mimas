package backup

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"testing"
	"time"
)

func TestPublishIsPrivateNeverOverwritesAndCleansFailures(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "copy.age")
	write := func(w io.Writer) error { _, err := io.WriteString(w, "ciphertext"); return err }
	published, err := publish(t.Context(), path, write)
	if err != nil {
		t.Fatal(err)
	}
	want := sha256.Sum256([]byte("ciphertext"))
	if published.sha256 != hex.EncodeToString(want[:]) || published.info.Size() != int64(len("ciphertext")) {
		t.Fatal("wrong ciphertext digest or size")
	}
	if _, err := publish(t.Context(), path, func(w io.Writer) error { _, err := io.WriteString(w, "replacement"); return err }); err == nil {
		t.Fatal("existing backup was overwritten")
	}
	data, _ := os.ReadFile(path)
	if string(data) != "ciphertext" {
		t.Fatal("original backup changed")
	}
	info, _ := os.Stat(path)
	if runtime.GOOS != "windows" && info.Mode().Perm() != 0600 {
		t.Fatal("backup is exposed")
	}
	failed := filepath.Join(dir, "failed.age")
	if _, err := publish(t.Context(), failed, func(w io.Writer) error { w.Write([]byte("partial")); return errors.New("writer failure") }); err == nil {
		t.Fatal("failed writer succeeded")
	}
	if _, err := os.Lstat(failed); !os.IsNotExist(err) {
		t.Fatal("partial file was published")
	}
	entries, _ := os.ReadDir(dir)
	if len(entries) != 1 {
		t.Fatal("temporary files were left behind")
	}
}

func TestRetentionKeepsSevenDistinctDaysAndUnknownFiles(t *testing.T) {
	dir := t.TempDir()
	now := time.Date(2026, 12, 2, 12, 0, 0, 0, time.UTC)
	var names []string
	for day := 0; day < 10; day++ {
		for hour := 0; hour < 2; hour++ {
			name := generationName(now.AddDate(0, 0, -day).Add(time.Duration(hour) * time.Hour))
			names = append(names, name)
			if err := os.WriteFile(filepath.Join(dir, name), []byte("age"), 0600); err != nil {
				t.Fatal(err)
			}
		}
	}
	if err := os.WriteFile(filepath.Join(dir, "important.age"), []byte("keep"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := Prune(dir, 6); err == nil {
		t.Fatal("retention below seven days accepted")
	}
	n, err := Prune(dir, 7)
	if err != nil || n != 6 {
		t.Fatalf("prune: %d %v", n, err)
	}
	for i, name := range names {
		_, err := os.Stat(filepath.Join(dir, name))
		if i < 14 && err != nil {
			t.Fatal("one of the seven most recent days was lost")
		}
		if i >= 14 && !os.IsNotExist(err) {
			t.Fatal("old generation remains")
		}
	}
	if _, err := os.Stat(filepath.Join(dir, "important.age")); err != nil {
		t.Fatal("unrecognized file was deleted")
	}
}

func TestPublishDoesNotPublishAfterCancellation(t *testing.T) {
	path := filepath.Join(t.TempDir(), "cancelled.age")
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	_, err := publish(ctx, path, func(w io.Writer) error { _, err := io.WriteString(w, "ciphertext"); cancel(); return err })
	if !errors.Is(err, context.Canceled) {
		t.Fatalf("cancellation ignored: %v", err)
	}
	if _, err := os.Lstat(path); !os.IsNotExist(err) {
		t.Fatal("cancelled backup was published")
	}
}
