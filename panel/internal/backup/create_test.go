package backup

import (
	"archive/tar"
	"bytes"
	"context"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"filippo.io/age"
	panelcrypto "github.com/1mishots/mimas/panel/internal/crypto"
	"github.com/1mishots/mimas/panel/internal/db"
	"github.com/1mishots/mimas/panel/internal/dbtest"
	"github.com/1mishots/mimas/panel/internal/schema"
)

func postgresDumpForTest(t *testing.T) string {
	t.Helper()
	executable, err := exec.LookPath("pg_dump")
	_, restoreErr := exec.LookPath("pg_restore")
	if err != nil || restoreErr != nil {
		if os.Getenv("MIMAS_TEST_DATABASE_REQUIRED") == "1" {
			t.Fatal("PostgreSQL 18 pg_dump/pg_restore are required, not skipped")
		}
		t.Skip("PostgreSQL 18 tools required")
	}
	return executable
}

func TestCreateDumpsRealPostgresAndRestoresEncryptedData(t *testing.T) {
	executable := postgresDumpForTest(t)
	d, owner, app, oldKey := snapshotFixture(t)
	path := filepath.Join(t.TempDir(), "backup-kek")
	// Use a fresh fixture key, rewrap the registry, then retain exactly those bytes.
	if err := panelcrypto.InitKeyFile(path); err != nil {
		t.Fatal(err)
	}
	newKey, err := panelcrypto.LoadKeyFile(path)
	if err != nil {
		t.Fatal(err)
	}
	ring, err := panelcrypto.Open(t.Context(), app, oldKey)
	if err != nil {
		t.Fatal(err)
	}
	if err := ring.RotateKEK(t.Context(), newKey); err != nil {
		t.Fatal(err)
	}
	ring, err = panelcrypto.Open(t.Context(), app, newKey)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := owner.Exec(t.Context(), `CREATE TABLE mimas.backup_test_secrets(id uuid PRIMARY KEY,seed bytea);
	 COMMENT ON COLUMN mimas.backup_test_secrets.id IS 'mimas:class=public';
	 COMMENT ON COLUMN mimas.backup_test_secrets.seed IS 'mimas:class=secret-encrypted;dek=totp-seed';
	 CREATE TRIGGER mimas_envelope_seed BEFORE INSERT OR UPDATE ON mimas.backup_test_secrets FOR EACH ROW EXECUTE FUNCTION mimas.check_encrypted_envelope('seed','totp-seed')`); err != nil {
		t.Fatal(err)
	}
	id, err := panelcrypto.NewID()
	if err != nil {
		t.Fatal(err)
	}
	where := panelcrypto.Location{Purpose: "totp-seed", Table: "mimas.backup_test_secrets", Column: "seed", RowID: id}
	value, err := ring.Encrypt(t.Context(), where, []byte("backup-secret-roundtrip"))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := app.Exec(t.Context(), `INSERT INTO mimas.backup_test_secrets VALUES($1,$2)`, id, value); err != nil {
		t.Fatal(err)
	}
	first, _ := age.GenerateX25519Identity()
	second, _ := age.GenerateX25519Identity()
	directory := t.TempDir()
	if err := os.Chmod(directory, 0700); err != nil {
		t.Fatal(err)
	}
	result, err := Create(t.Context(), owner, d.OwnerURL, Options{Recipients: []string{first.Recipient().String(), second.Recipient().String()}, KEKFile: path, Directory: directory, TempDir: t.TempDir(), PGDump: executable, PanelVersion: "test-build"})
	if err != nil {
		t.Fatal(err)
	}
	for _, key := range []*age.X25519Identity{first, second} {
		f, err := os.Open(result.Path)
		if err != nil {
			t.Fatal(err)
		}
		m, err := Verify(t.Context(), f, []age.Identity{key}, result.SHA256, t.TempDir())
		f.Close()
		expected, _ := schema.ExpectedVersion()
		if err != nil || m.ControlEpoch != 1 || m.SchemaVersion != expected {
			t.Fatalf("verify real backup: %v", err)
		}
	}
	parts := readArchiveParts(t, result.Path, first)
	if !bytes.HasPrefix(parts[DatabasePart], []byte("PGDMP")) || len(parts[KEKPart]) != 32 {
		t.Fatal("database custom dump or KEK missing")
	}
	// This is an isolated round trip of pg_dump, not a production restore command.
	target := dbtest.Fresh(t)
	connDir := t.TempDir()
	env, err := connectionFiles(dbtest.InDatabase(t, target.Name), connDir)
	if err != nil {
		t.Fatal(err)
	}
	cmd := exec.CommandContext(t.Context(), "pg_restore", "--exit-on-error", "--dbname=service=mimas_backup")
	cmd.Env = env
	cmd.Stdin = bytes.NewReader(parts[DatabasePart])
	if output, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("restore isolated database: %v %s", err, output)
	}
	restored, err := db.Open(t.Context(), target.AppURL)
	if err != nil {
		t.Fatal(err)
	}
	defer restored.Close()
	restoredKeyPath := filepath.Join(t.TempDir(), "restored-kek")
	if err := os.WriteFile(restoredKeyPath, parts[KEKPart], 0400); err != nil {
		t.Fatal(err)
	}
	restoredKey, err := panelcrypto.LoadKeyFile(restoredKeyPath)
	if err != nil {
		t.Fatal(err)
	}
	restoredRing, err := panelcrypto.Open(t.Context(), restored, restoredKey)
	if err != nil {
		t.Fatal(err)
	}
	var ciphertext []byte
	if err := restored.QueryRow(t.Context(), `SELECT seed FROM mimas.backup_test_secrets WHERE id=$1`, id).Scan(&ciphertext); err != nil {
		t.Fatal(err)
	}
	plain, err := restoredRing.Decrypt(t.Context(), where, ciphertext)
	if err != nil || string(plain) != "backup-secret-roundtrip" {
		t.Fatalf("restored secret unavailable: %v", err)
	}
	var events int
	if err := owner.QueryRow(t.Context(), `SELECT count(*) FROM mimas.audit_events WHERE action='backup.created'`).Scan(&events); err != nil || events != 1 {
		t.Fatalf("backup audit: %d %v", events, err)
	}
}

func TestCreateRejectsMissingRecipientsBeforeReadingSecrets(t *testing.T) {
	_, err := Create(context.Background(), nil, "credential-marker", Options{KEKFile: "missing", Output: "missing/file", Recipients: []string{"bad"}})
	if err != ErrRecipients || strings.Contains(err.Error(), "credential-marker") {
		t.Fatalf("recipient check did not run first: %v", err)
	}
}

func readArchiveParts(t *testing.T, path string, id *age.X25519Identity) map[string][]byte {
	t.Helper()
	f, err := os.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	r, err := age.Decrypt(f, id)
	if err != nil {
		t.Fatal(err)
	}
	tr := tar.NewReader(r)
	out := map[string][]byte{}
	for {
		h, err := tr.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			t.Fatal(err)
		}
		out[h.Name], err = io.ReadAll(tr)
		if err != nil {
			t.Fatal(err)
		}
	}
	if _, err := io.Copy(io.Discard, r); err != nil {
		t.Fatal(err)
	}
	return out
}
