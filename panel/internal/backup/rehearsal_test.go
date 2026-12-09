package backup

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"errors"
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

func TestRehearsalRestoresVerifiedBackup(t *testing.T) {
	if runtime.GOOS != "linux" || os.Geteuid() == 0 {
		t.Skip("rehearsal needs an unprivileged Linux user")
	}
	for _, name := range []string{"initdb", "postgres", "pg_restore"} {
		if _, err := exec.LookPath(name); err != nil {
			if os.Getenv("MIMAS_TEST_REHEARSAL_REQUIRED") == "1" {
				t.Fatal(err)
			}
			t.Skip("PostgreSQL 18 server tools are needed for rehearsal")
		}
	}
	dump := postgresDumpForTest(t)
	d, owner, app, original := snapshotFixture(t)
	nodeRoot := t.TempDir()
	kekPath := filepath.Join(nodeRoot, "kek")
	if err := panelcrypto.InitKeyFile(kekPath); err != nil {
		t.Fatal(err)
	}
	key, err := panelcrypto.LoadKeyFile(kekPath)
	if err != nil {
		t.Fatal(err)
	}
	ring, err := panelcrypto.Open(t.Context(), app, original)
	if err != nil {
		t.Fatal(err)
	}
	if err := ring.RotateKEK(t.Context(), key); err != nil {
		t.Fatal(err)
	}
	ca, err := pki.Generate(time.Now())
	if err != nil {
		t.Fatal(err)
	}
	keyPath, certPath := filepath.Join(nodeRoot, "key"), filepath.Join(nodeRoot, "cert")
	if err := ca.WriteFiles(keyPath, certPath); err != nil {
		t.Fatal(err)
	}
	if _, err := owner.Exec(t.Context(), "INSERT INTO mimas.nodes(name) VALUES('rehearsal-node')"); err != nil {
		t.Fatal(err)
	}

	first, err := age.GenerateX25519Identity()
	if err != nil {
		t.Fatal(err)
	}
	second, err := age.GenerateX25519Identity()
	if err != nil {
		t.Fatal(err)
	}
	recipients := []string{first.Recipient().String(), second.Recipient().String()}
	identity := []age.Identity{first}
	dir := t.TempDir()
	if err := os.Chmod(dir, 0700); err != nil {
		t.Fatal(err)
	}
	result, err := Create(t.Context(), owner, d.OwnerURL, Options{
		Recipients: recipients, Directory: dir, TempDir: t.TempDir(),
		KEKFile: kekPath, CAKeyFile: keyPath, CACertFile: certPath,
		PGDump: dump, PanelVersion: "rehearsal-test",
	})
	if err != nil {
		t.Fatal(err)
	}
	ciphertext, err := os.ReadFile(result.Path)
	if err != nil {
		t.Fatal(err)
	}
	// A path with spaces must still produce exactly one socket directory.
	work := filepath.Join(t.TempDir(), "a b")
	if err := os.Mkdir(work, 0700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PGHOST", "invalid-rehearsal-host.invalid")
	t.Setenv("PGHOSTADDR", "192.0.2.1")
	t.Setenv("PGDATABASE", "wrong-db")
	t.Setenv("PGSERVICE", "invalid-rehearsal-service")
	t.Setenv("PGOPTIONS", "-c default_transaction_read_only=on")

	t.Run("restore", func(t *testing.T) {
		m, err := Rehearse(t.Context(), bytes.NewReader(ciphertext), identity, result.SHA256, work)
		if err != nil || m.ControlEpoch != 1 || len(m.Nodes) != 1 {
			t.Fatalf("rehearse real backup: %+v, %v", m, err)
		}
		assertRehearsalClean(t, work)
	})

	for _, test := range []struct {
		name   string
		change func(*Manifest, map[string][]byte)
		want   error
	}{
		{"schema", func(m *Manifest, _ map[string][]byte) { m.SchemaVersion++ }, errRehearsalVersion},
		{"counters", func(m *Manifest, _ map[string][]byte) { m.ControlEpoch++ }, errRehearsalState},
		{"restore id", func(m *Manifest, _ map[string][]byte) { m.RestoreID = "0b6f6d7e-8c1a-4f2b-9d3e-4a5b6c7d8e9f" }, errRehearsalState},
		{"KEK", func(_ *Manifest, parts map[string][]byte) { parts[KEKPart][0] ^= 1 }, errRehearsalKEK},
		{"CA", func(_ *Manifest, parts map[string][]byte) { parts[CACertPart][0] = '!' }, errRehearsalCA},
		{"restore error", func(_ *Manifest, parts map[string][]byte) { parts[DatabasePart][0] = '!' }, errRehearsalRestore},
	} {
		t.Run(test.name, func(t *testing.T) {
			// The outer archive, checksum, and part digests all validate.
			parts := readArchiveParts(t, result.Path, first)
			defer clear(parts[KEKPart])
			defer clear(parts[CAKeyPart])
			manifest := result.Manifest
			manifest.Parts = nil
			test.change(&manifest, parts)
			var repacked bytes.Buffer
			var inputs []Part
			for _, name := range []string{DatabasePart, KEKPart, CAKeyPart, CACertPart} {
				data := parts[name]
				inputs = append(inputs, Part{Name: name, Size: int64(len(data)), Open: func() (io.ReadCloser, error) {
					return io.NopCloser(bytes.NewReader(data)), nil
				}})
			}
			if _, err := Write(t.Context(), &repacked, recipients, manifest, inputs); err != nil {
				t.Fatal(err)
			}
			digest := sha256.Sum256(repacked.Bytes())
			_, err := Rehearse(t.Context(), &repacked, identity, hex.EncodeToString(digest[:]), work)
			if !errors.Is(err, test.want) {
				t.Fatalf("want %v, got %v", test.want, err)
			}
			assertRehearsalClean(t, work)
		})
	}
}

func assertRehearsalClean(t *testing.T, work string) {
	t.Helper()
	if files, err := os.ReadDir(work); err != nil || len(files) != 0 {
		t.Fatalf("temporary rehearsal data left behind: %v, %v", files, err)
	}
}

func TestRehearsalRefusesDigestBeforeLookingForPostgres(t *testing.T) {
	t.Setenv("PATH", t.TempDir())
	id, err := age.GenerateX25519Identity()
	if err != nil {
		t.Fatal(err)
	}
	work := t.TempDir()
	_, err = Rehearse(t.Context(), strings.NewReader("untrusted archive"), []age.Identity{id}, strings.Repeat("0", 64), work)
	if !errors.Is(err, ErrArchive) {
		t.Fatalf("wanted archive error before trying PostgreSQL: %v", err)
	}
	if files, err := os.ReadDir(work); err != nil || len(files) != 0 {
		t.Fatalf("temporary verification data left behind: %v, %v", files, err)
	}
}
