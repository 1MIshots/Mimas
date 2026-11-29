package restore

import (
	"archive/tar"
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func ageTool(t *testing.T, environment, fallback string) string {
	t.Helper()
	path := os.Getenv(environment)
	if path == "" {
		path, _ = exec.LookPath(fallback)
	}
	if path == "" {
		if os.Getenv("MIMAS_AGE_REQUIRED") == "1" {
			t.Fatal("required age tool unavailable")
		}
		t.Skip("age integration tools not installed")
	}
	return path
}

type fixture struct {
	age, keygen, root      string
	identities, recipients []string
	files                  map[string][]byte
	meta                   Metadata
}

func newFixture(t *testing.T) fixture {
	t.Helper()
	f := fixture{age: ageTool(t, "MIMAS_AGE_BIN", "age"), keygen: ageTool(t, "MIMAS_AGE_KEYGEN", "age-keygen"), root: t.TempDir(),
		meta:  Metadata{PanelVersion: PanelVersion, SchemaVersion: 1, PostgresMajor: 18, ControlEpoch: 7, CreatedAt: time.Now().UTC()},
		files: map[string][]byte{"db.dump": bytes.Repeat([]byte("test database record\n"), 10000), "keys/kek": bytes.Repeat([]byte{0x42}, 32), "state/quota.json": []byte(`{"recovery_required":true}`)}}
	// Offline identities are outside the simulated panel's directory.
	for i := 0; i < 3; i++ {
		path := filepath.Join(t.TempDir(), "identity.txt")
		if err := exec.Command(f.keygen, "-o", path).Run(); err != nil {
			t.Fatal("test identity generation failed")
		}
		public, err := exec.Command(f.keygen, "-y", path).Output()
		if err != nil {
			t.Fatal("public recipient derivation failed")
		}
		f.identities = append(f.identities, path)
		f.recipients = append(f.recipients, strings.TrimSpace(string(public)))
	}
	return f
}

func (f fixture) create(t *testing.T) string {
	t.Helper()
	path := filepath.Join(f.root, "backup.age")
	if err := Create(context.Background(), f.age, path, f.recipients[:2], f.meta, f.files); err != nil {
		t.Fatal(err)
	}
	return path
}

func TestBothOfflineRecipientsRestoreIntoRecovery(t *testing.T) {
	f := newFixture(t)
	encrypted := f.create(t)
	ciphertext, _ := os.ReadFile(encrypted)
	digest := sha256.Sum256(ciphertext)
	for _, identity := range f.identities[:2] {
		parent := t.TempDir()
		dir, manifest, err := RestoreVerified(context.Background(), f.age, encrypted, identity, parent, hex.EncodeToString(digest[:]))
		if err != nil {
			t.Fatal(err)
		}
		if manifest.ControlEpoch != 7 {
			t.Fatal("backup control epoch lost")
		}
		for name, want := range f.files {
			got, err := os.ReadFile(filepath.Join(dir, filepath.FromSlash(name)))
			if err != nil || !bytes.Equal(got, want) {
				t.Fatalf("restored artifact differs: %s", name)
			}
		}
		marker, err := os.ReadFile(filepath.Join(dir, "RECOVERY.json"))
		if err != nil {
			t.Fatal("recovery marker missing")
		}
		var state struct {
			Mode         string `json:"mode"`
			ControlEpoch uint64 `json:"control_epoch"`
		}
		if json.Unmarshal(marker, &state) != nil || state.Mode != "recovery" || state.ControlEpoch != 7 {
			t.Fatal("restore is not fenced in recovery")
		}
		if info, err := os.Stat(filepath.Join(dir, "keys/kek")); err != nil || info.Mode().Perm()&0077 != 0 {
			t.Fatal("KEK permissions are not private")
		}
	}
}

func TestCreateNeedsTwoDistinctRecipientsAndPreservesExistingOutput(t *testing.T) {
	f := newFixture(t)
	for _, recipients := range [][]string{f.recipients[:1], {f.recipients[0], f.recipients[0]}} {
		path := filepath.Join(f.root, "invalid.age")
		if err := Create(context.Background(), f.age, path, recipients, f.meta, f.files); !errors.Is(err, ErrInvalid) {
			t.Fatalf("unsafe recipient set accepted: %v", err)
		}
		if _, err := os.Stat(path); !os.IsNotExist(err) {
			t.Fatal("invalid backup was published")
		}
	}
	path := f.create(t)
	before, _ := os.ReadFile(path)
	if err := Create(context.Background(), f.age, path, f.recipients[:2], f.meta, f.files); !errors.Is(err, ErrExists) {
		t.Fatalf("existing output not protected: %v", err)
	}
	after, _ := os.ReadFile(path)
	if !bytes.Equal(before, after) {
		t.Fatal("existing backup overwritten")
	}
}

func TestAuthenticationFailureLeavesNoRestoredFiles(t *testing.T) {
	f := newFixture(t)
	source := f.create(t)
	ciphertext, _ := os.ReadFile(source)
	for _, kind := range []string{"wrong identity", "late corruption", "truncated"} {
		t.Run(kind, func(t *testing.T) {
			input := source
			identity := f.identities[0]
			if kind == "wrong identity" {
				identity = f.identities[2]
			} else {
				bad := append([]byte(nil), ciphertext...)
				if kind == "truncated" {
					bad = bad[:len(bad)-1]
				} else {
					bad[len(bad)-20] ^= 1
				}
				input = filepath.Join(t.TempDir(), "bad.age")
				os.WriteFile(input, bad, 0600)
			}
			parent := t.TempDir()
			dir, _, err := Restore(context.Background(), f.age, input, identity, parent)
			if !errors.Is(err, ErrDecrypt) || dir != "" {
				t.Fatalf("unauthenticated content restored: %v", err)
			}
			entries, _ := os.ReadDir(parent)
			if len(entries) != 0 {
				t.Fatal("failed restore left plaintext or partial artifacts")
			}
		})
	}
}

func TestValidCiphertextReplacementCannotChangeTrustedBackup(t *testing.T) {
	f := newFixture(t)
	original := f.create(t)
	raw, _ := os.ReadFile(original)
	expected := sha256.Sum256(raw)
	// Anyone with public recipients can encrypt a different valid archive.
	// Checksums inside that replacement do not establish who produced it.
	replacement := f.rawArchive(t, nil, nil)
	parent := t.TempDir()
	dir, _, err := RestoreVerified(context.Background(), f.age, replacement, f.identities[0], parent, hex.EncodeToString(expected[:]))
	if !errors.Is(err, ErrInvalid) || dir != "" {
		t.Fatalf("ciphertext replacement accepted without trusted digest match: %v", err)
	}
	entries, _ := os.ReadDir(parent)
	if len(entries) != 0 {
		t.Fatal("replacement left restored files")
	}
}

func (f fixture) rawArchive(t *testing.T, change func(*Manifest), entries []*tar.Header) string {
	t.Helper()
	manifest := Manifest{Format: 1, Metadata: f.meta, Files: map[string]string{}}
	for name, data := range f.files {
		sum := sha256.Sum256(data)
		manifest.Files[name] = hex.EncodeToString(sum[:])
	}
	if change != nil {
		change(&manifest)
	}
	metadata, _ := json.Marshal(manifest)
	var archive bytes.Buffer
	tw := tar.NewWriter(&archive)
	all := []*tar.Header{{Name: "manifest.json", Mode: 0600, Size: int64(len(metadata)), Typeflag: tar.TypeReg}}
	for name, data := range f.files {
		all = append(all, &tar.Header{Name: name, Mode: 0600, Size: int64(len(data)), Typeflag: tar.TypeReg})
	}
	all = append(all, entries...)
	for _, header := range all {
		if err := tw.WriteHeader(header); err != nil {
			t.Fatal(err)
		}
		if header.Name == "manifest.json" {
			tw.Write(metadata)
		} else if data, ok := f.files[header.Name]; ok && header.Size > 0 {
			tw.Write(data)
		}
	}
	if err := tw.Close(); err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(t.TempDir(), "raw.age")
	cmd := exec.Command(f.age, "--encrypt", "-r", f.recipients[0], "-r", f.recipients[1], "-o", path)
	cmd.Stdin = &archive
	if err := cmd.Run(); err != nil {
		t.Fatal("raw test archive encryption failed")
	}
	return path
}

func TestAuthenticatedButInvalidArchiveIsRejected(t *testing.T) {
	f := newFixture(t)
	tests := []struct {
		name    string
		edit    func(*Manifest)
		headers []*tar.Header
	}{
		{"wrong checksum", func(m *Manifest) { m.Files["db.dump"] = strings.Repeat("0", 64) }, nil},
		{"future schema", func(m *Manifest) { m.SchemaVersion = 2 }, nil},
		{"missing manifest entry", func(m *Manifest) { delete(m.Files, "keys/kek") }, nil},
		{"path traversal", nil, []*tar.Header{{Name: "../outside", Mode: 0600, Typeflag: tar.TypeReg}}},
		{"symlink", nil, []*tar.Header{{Name: "redirect", Typeflag: tar.TypeSymlink, Linkname: "/etc/passwd"}}},
		{"duplicate entry", nil, []*tar.Header{{Name: "keys/kek", Mode: 0600, Size: 32, Typeflag: tar.TypeReg}}},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			input := f.rawArchive(t, tc.edit, tc.headers)
			parent := t.TempDir()
			dir, _, err := Restore(context.Background(), f.age, input, f.identities[0], parent)
			if !errors.Is(err, ErrInvalid) || dir != "" {
				t.Fatalf("invalid archive accepted: %v", err)
			}
			entries, _ := os.ReadDir(parent)
			if len(entries) != 0 {
				t.Fatal("rejected archive changed destination")
			}
		})
	}
}
