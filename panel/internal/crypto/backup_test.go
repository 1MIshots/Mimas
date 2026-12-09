package crypto_test

import (
	"bytes"
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"testing"

	panelcrypto "github.com/1mishots/mimas/panel/internal/crypto"
	"github.com/jackc/pgx/v5"
)

func TestBackupKeyUsesOneValidatedFile(t *testing.T) {
	path := filepath.Join(t.TempDir(), "kek")
	if err := panelcrypto.InitKeyFile(path); err != nil {
		t.Fatal(err)
	}
	key, raw, err := panelcrypto.LoadKeyFileForBackup(path)
	if err != nil {
		t.Fatal(err)
	}
	defer clear(raw)
	want, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	defer clear(want)
	loaded, err := panelcrypto.LoadKeyFile(path)
	if err != nil || key != loaded || !bytes.Equal(raw, want) || len(raw) != 32 {
		t.Fatalf("backup key differs from the private source: %v", err)
	}
	if runtime.GOOS != "windows" {
		if err := os.Chmod(path, 0644); err != nil {
			t.Fatal(err)
		}
		if _, raw, err := panelcrypto.LoadKeyFileForBackup(path); err == nil || raw != nil {
			t.Fatal("an unprotected KEK was supplied to backup")
		}
	}
}

func TestBackupValidatesKeysInTheExportedSnapshot(t *testing.T) {
	app, owner, _ := keyFixture(t)
	ctx := t.Context()
	key := kek(t)
	if _, err := panelcrypto.Open(ctx, app, key); err != nil {
		t.Fatal(err)
	}
	tx, err := owner.BeginTx(ctx, pgx.TxOptions{IsoLevel: pgx.RepeatableRead, AccessMode: pgx.ReadOnly})
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback(ctx)
	if err := panelcrypto.ValidateBackupKey(ctx, tx, key); err != nil {
		t.Fatal(err)
	}
	if err := panelcrypto.ValidateBackupKey(ctx, tx, kek(t)); !errors.Is(err, panelcrypto.ErrKey) {
		t.Fatalf("an unrelated KEK accepted: %v", err)
	}
	if _, err := tx.Exec(ctx, "SELECT pg_export_snapshot()"); err != nil {
		t.Fatal(err)
	}
}

func TestRestoredKeyFileIsNewPrivateAndExact(t *testing.T) {
	dir := t.TempDir()
	var raw [32]byte
	for i := range raw {
		raw[i] = byte(i + 1)
	}
	path := filepath.Join(dir, "kek")
	if err := panelcrypto.WriteKeyFile(path, raw); err != nil {
		t.Fatal(err)
	}
	if runtime.GOOS != "windows" {
		info, err := os.Stat(path)
		if err != nil || info.Mode().Perm() != 0400 {
			t.Fatalf("restored KEK file must be 0400: %v, %v", info, err)
		}
	}
	_, got, err := panelcrypto.LoadKeyFileForBackup(path)
	if err != nil || !bytes.Equal(got, raw[:]) {
		t.Fatalf("restored KEK differs from the backup bytes: %v", err)
	}
	clear(got)
	// An existing file, even an unrelated one, is never overwritten.
	other := filepath.Join(dir, "existing")
	if err := os.WriteFile(other, []byte("keep"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := panelcrypto.WriteKeyFile(other, raw); err == nil {
		t.Fatal("an existing file was replaced by a restored KEK")
	}
	if data, _ := os.ReadFile(other); string(data) != "keep" {
		t.Fatal("refused restore changed the existing file")
	}
}
