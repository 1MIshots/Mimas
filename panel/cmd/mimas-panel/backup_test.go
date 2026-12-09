package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"

	"filippo.io/age"
	"github.com/1mishots/mimas/panel/internal/backup"
)

func TestVerifyBackupWorksWithoutPanelConfigurationAndRejectsDamage(t *testing.T) {
	first, _ := age.GenerateX25519Identity()
	second, _ := age.GenerateX25519Identity()
	m := backup.Manifest{FormatVersion: backup.FormatVersion, PanelVersion: "test", SchemaVersion: 19, PostgreSQLVersion: "18.7", CreatedAt: time.Now(), ControlEpoch: 1,
		RestoreID: "6f1c2b3a-4d5e-4f60-8a7b-9c0d1e2f3a4b"}
	var ciphertext bytes.Buffer
	part := func(name string, b []byte) backup.Part {
		return backup.Part{Name: name, Size: int64(len(b)), Open: func() (io.ReadCloser, error) { return io.NopCloser(bytes.NewReader(b)), nil }}
	}
	if _, err := backup.Write(t.Context(), &ciphertext, []string{first.Recipient().String(), second.Recipient().String()}, m, []backup.Part{part(backup.DatabasePart, []byte("PGDMP-test")), part(backup.KEKPart, make([]byte, 32))}); err != nil {
		t.Fatal(err)
	}
	dir := t.TempDir()
	path := filepath.Join(dir, "copy.age")
	identity := filepath.Join(dir, "identity")
	if err := os.WriteFile(path, ciphertext.Bytes(), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(identity, []byte(first.String()+"\n"), 0600); err != nil {
		t.Fatal(err)
	}
	h := sha256.Sum256(ciphertext.Bytes())
	args := []string{"verify-backup", "-in", path, "-identity-file", identity, "-sha256", hex.EncodeToString(h[:]), "-config", filepath.Join(dir, "no-config")}
	if err := run(args); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, ciphertext.Bytes()[:ciphertext.Len()-1], 0600); err != nil {
		t.Fatal(err)
	}
	if err := run(args); err == nil {
		t.Fatal("damaged backup was accepted")
	}
}

func TestBackupCommandChecksRecipientsBeforeConnecting(t *testing.T) {
	dir := t.TempDir()
	urlFile := filepath.Join(dir, "owner-url")
	settings := filepath.Join(dir, "panel.json")
	if err := os.WriteFile(urlFile, []byte("postgres://mimas_owner:synthetic@127.0.0.1:1/mimas?sslmode=disable"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(settings, []byte(fmt.Sprintf(`{"listen":"127.0.0.1:8080","database_url_file":"missing-app-url","migrate_database_url_file":%q,"authorization_lease_ttl":"1h","backup":{"recipients":[]}}`, urlFile)), 0600); err != nil {
		t.Fatal(err)
	}
	if err := run([]string{"backup", "-config", settings, "-out", filepath.Join(dir, "new.age")}); err != backup.ErrRecipients {
		t.Fatalf("backup tried to connect before checking recipients: %v", err)
	}
}

func TestRestoreCommandNeedsTrustedChecksumBeforeConnecting(t *testing.T) {
	dir := t.TempDir()
	urlFile := filepath.Join(dir, "owner-url")
	settings := filepath.Join(dir, "panel.json")
	if err := os.WriteFile(urlFile, []byte("postgres://mimas_owner:synthetic@127.0.0.1:1/mimas?sslmode=disable"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(settings, []byte(fmt.Sprintf(`{"listen":"127.0.0.1:8080","database_url_file":"missing-app-url","migrate_database_url_file":%q,"authorization_lease_ttl":"1h","kek_file":%q}`, urlFile, filepath.Join(dir, "kek"))), 0600); err != nil {
		t.Fatal(err)
	}
	identity, _ := age.GenerateX25519Identity()
	identityFile := filepath.Join(dir, "identity")
	if err := os.WriteFile(identityFile, []byte(identity.String()+"\n"), 0600); err != nil {
		t.Fatal(err)
	}
	err := run([]string{"restore", "-config", settings, "-in", filepath.Join(dir, "copy.age"), "-identity-file", identityFile})
	if err == nil || !strings.Contains(err.Error(), "-sha256") {
		t.Fatalf("restore went on without a trusted checksum: %v", err)
	}
	if runtime.GOOS != "windows" {
		if err := os.Chmod(identityFile, 0644); err != nil {
			t.Fatal(err)
		}
		err := run([]string{"restore", "-config", settings, "-in", filepath.Join(dir, "copy.age"), "-identity-file", identityFile, "-sha256", strings.Repeat("0", 64)})
		if err == nil || !strings.Contains(err.Error(), "chmod 600") {
			t.Fatalf("restore accepted a readable age identity: %v", err)
		}
	}
}
