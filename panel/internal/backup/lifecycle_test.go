package backup

import (
	"bytes"
	"context"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"

	"filippo.io/age"
	panelcrypto "github.com/1mishots/mimas/panel/internal/crypto"
	"github.com/1mishots/mimas/panel/internal/pki"
)

func TestBackupKeyAndDatabaseSnapshotStayTogetherDuringRotation(t *testing.T) {
	executable := postgresDumpForTest(t)
	d, owner, app, oldKey := snapshotFixture(t)
	ring, err := panelcrypto.Open(t.Context(), app, oldKey)
	if err != nil {
		t.Fatal(err)
	}
	nextPath := filepath.Join(t.TempDir(), "next-kek")
	if err := panelcrypto.InitKeyFile(nextPath); err != nil {
		t.Fatal(err)
	}
	next, err := panelcrypto.LoadKeyFile(nextPath)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(t.Context(), 15*time.Second)
	defer cancel()
	var before string
	if err := owner.QueryRow(ctx, `SELECT encode(wrapped,'hex') FROM mimas.encryption_keys WHERE purpose='totp-seed' AND write_active`).Scan(&before); err != nil {
		t.Fatal(err)
	}
	if _, err := owner.Exec(ctx, `INSERT INTO mimas.users(handle) VALUES('snapshot-before')`); err != nil {
		t.Fatal(err)
	}
	if err := WithSnapshot(ctx, owner, oldKey, "test", func(id string, m Manifest) error {
		// Rotation commits AFTER export, without a long-lived key lock. Both
		// pg_dump and the key check still see the complete pre-rotation registry.
		if err := ring.RotateKEK(ctx, next); err != nil {
			return err
		}
		if _, err := owner.Exec(ctx, `INSERT INTO mimas.users(handle) VALUES('snapshot-after')`); err != nil {
			return err
		}
		var after string
		if err := owner.QueryRow(ctx, `SELECT encode(wrapped,'hex') FROM mimas.encryption_keys WHERE purpose='totp-seed' AND write_active`).Scan(&after); err != nil {
			return err
		}
		part, err := stageDump(ctx, executable, d.OwnerURL, id, t.TempDir())
		if err != nil {
			return err
		}
		r, err := part.Open()
		if err != nil {
			return err
		}
		defer r.Close()
		data, err := io.ReadAll(r)
		if err != nil {
			return err
		}
		cmd := exec.CommandContext(ctx, "pg_restore", "--data-only", "--table=users", "--table=encryption_keys", "--file=-")
		cmd.Stdin = bytes.NewReader(data)
		script, err := cmd.Output()
		if err != nil {
			return err
		}
		if !bytes.Contains(script, []byte("snapshot-before")) || bytes.Contains(script, []byte("snapshot-after")) || !bytes.Contains(script, []byte(before)) || bytes.Contains(script, []byte(after)) {
			t.Fatal("pg_dump mixed the current database with an older KEK/manifest")
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	if err := WithSnapshot(t.Context(), owner, oldKey, "test", func(string, Manifest) error { t.Fatal("old KEK accepted against new registry"); return nil }); err == nil {
		t.Fatal("mismatched backup key accepted")
	}
	if err := WithSnapshot(t.Context(), owner, next, "test", func(string, Manifest) error { return nil }); err != nil {
		t.Fatal("current KEK rejected")
	}
}

func TestCreateIncludesCAForNodesAndKeepsOldCopiesOnFailure(t *testing.T) {
	executable := postgresDumpForTest(t)
	d, owner, app, oldKey := snapshotFixture(t)
	keyPath := filepath.Join(t.TempDir(), "kek")
	if err := panelcrypto.InitKeyFile(keyPath); err != nil {
		t.Fatal(err)
	}
	key, err := panelcrypto.LoadKeyFile(keyPath)
	if err != nil {
		t.Fatal(err)
	}
	ring, err := panelcrypto.Open(t.Context(), app, oldKey)
	if err != nil {
		t.Fatal(err)
	}
	if err := ring.RotateKEK(t.Context(), key); err != nil {
		t.Fatal(err)
	}
	if _, err := owner.Exec(t.Context(), `INSERT INTO mimas.nodes(name) VALUES('ca-backup-node')`); err != nil {
		t.Fatal(err)
	}
	a, _ := age.GenerateX25519Identity()
	b, _ := age.GenerateX25519Identity()
	directory := t.TempDir()
	os.Chmod(directory, 0700)
	for i := 0; i < 9; i++ {
		name := generationName(time.Now().AddDate(0, 0, -i))
		if err := os.WriteFile(filepath.Join(directory, name), []byte("old-ciphertext"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	work := t.TempDir()
	opts := Options{Recipients: []string{a.Recipient().String(), b.Recipient().String()}, KEKFile: keyPath, Directory: directory, TempDir: work, PGDump: executable, PanelVersion: "test"}
	if _, err := Create(t.Context(), owner, d.OwnerURL, opts); err == nil || !strings.Contains(err.Error(), "CA") {
		t.Fatalf("node backup omitted CA: %v", err)
	}
	entries, _ := os.ReadDir(directory)
	if len(entries) != 9 {
		t.Fatal("failed backup pruned existing generations")
	}
	ca, err := pki.Generate(time.Now())
	if err != nil {
		t.Fatal(err)
	}
	opts.CAKeyFile = filepath.Join(t.TempDir(), "ca-key")
	opts.CACertFile = filepath.Join(t.TempDir(), "ca-cert")
	if err := ca.WriteFiles(opts.CAKeyFile, opts.CACertFile); err != nil {
		t.Fatal(err)
	}
	if runtime.GOOS != "windows" {
		os.Chmod(opts.CAKeyFile, 0644)
		if _, err := Create(t.Context(), owner, d.OwnerURL, opts); err == nil {
			t.Fatal("public CA private key file accepted")
		}
		os.Chmod(opts.CAKeyFile, 0600)
	}
	result, err := Create(t.Context(), owner, d.OwnerURL, opts)
	if err != nil {
		t.Fatal(err)
	}
	parts := readArchiveParts(t, result.Path, a)
	if len(parts[CAKeyPart]) == 0 || len(parts[CACertPart]) == 0 || len(result.Manifest.Nodes) != 1 {
		t.Fatal("node trust or manifest missing")
	}
	entries, _ = os.ReadDir(work)
	if len(entries) != 0 {
		t.Fatal("temporary dump/credential directory left after backup")
	}
}
