package e2e

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"filippo.io/age"
	"github.com/1mishots/mimas/panel/internal/dbtest"
)

func TestEncryptedBackupCommandsWithTheRealBinary(t *testing.T) {
	if _, err := exec.LookPath("pg_dump"); err != nil {
		if os.Getenv("MIMAS_TEST_DATABASE_REQUIRED") == "1" {
			t.Fatal("backup needs PostgreSQL 18 tools")
		}
		t.Skip("PostgreSQL 18 tools required")
	}
	database := dbtest.Fresh(t)
	binary := build(t)
	listen := freePort(t)
	cfg := settings(t, database, listen)
	migrate(t, binary, cfg)
	first, err := age.GenerateX25519Identity()
	if err != nil {
		t.Fatal(err)
	}
	second, err := age.GenerateX25519Identity()
	if err != nil {
		t.Fatal(err)
	}
	directory := filepath.Join(t.TempDir(), "backups")
	if err := os.Mkdir(directory, 0700); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(cfg)
	if err != nil {
		t.Fatal(err)
	}
	var settings map[string]any
	if err := json.Unmarshal(data, &settings); err != nil {
		t.Fatal(err)
	}
	settings["backup"] = map[string]any{"directory": directory, "recipients": []string{first.Recipient().String(), second.Recipient().String()}}
	data, err = json.Marshal(settings)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(cfg, data, 0600); err != nil {
		t.Fatal(err)
	}
	p := start(t, binary, cfg)
	p.ready(t, listen)
	p.stop(t)
	// Backup uses only the owner URL; the application URL can be absent.
	if err := os.Remove(filepath.Join(filepath.Dir(cfg), "database-url")); err != nil {
		t.Fatal(err)
	}
	output := keyCommand(t, binary, "backup", "-config", cfg)
	entries, err := os.ReadDir(directory)
	if err != nil || len(entries) != 1 {
		t.Fatalf("backup file missing: %v", err)
	}
	path := filepath.Join(directory, entries[0].Name())
	ciphertext, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	sum := sha256.Sum256(ciphertext)
	digest := hex.EncodeToString(sum[:])
	if !strings.Contains(output, "SHA-256: "+digest) {
		t.Fatal("CLI did not report the ciphertext digest")
	}
	for i, identity := range []*age.X25519Identity{first, second} {
		identityFile := filepath.Join(t.TempDir(), "identity")
		if err := os.WriteFile(identityFile, []byte(identity.String()+"\n"), 0600); err != nil {
			t.Fatal(err)
		}
		verified := keyCommand(t, binary, "verify-backup", "-in", path, "-identity-file", identityFile, "-sha256", digest, "-config", filepath.Join(t.TempDir(), "no-config"))
		if !strings.Contains(verified, "backup verified:") {
			t.Fatalf("recipient %d verification missing", i)
		}
	}
	if _, err := exec.Command(binary, "backup", "-config", cfg, "-out", path).CombinedOutput(); err == nil {
		t.Fatal("CLI overwrote an existing archive")
	}
	after, err := os.ReadFile(path)
	if err != nil || !bytes.Equal(ciphertext, after) {
		t.Fatal("failed overwrite changed the existing copy")
	}
}
