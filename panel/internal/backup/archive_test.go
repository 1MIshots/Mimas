package backup_test

import (
	"archive/tar"
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"os"
	"runtime"
	"strings"
	"testing"
	"time"

	"filippo.io/age"
	"github.com/1mishots/mimas/panel/internal/backup"
)

func identities(t *testing.T) (*age.X25519Identity, *age.X25519Identity, *age.X25519Identity) {
	t.Helper()
	newID := func() *age.X25519Identity {
		id, err := age.GenerateX25519Identity()
		if err != nil {
			t.Fatal(err)
		}
		return id
	}
	return newID(), newID(), newID()
}

func digest(value []byte) string { sum := sha256.Sum256(value); return hex.EncodeToString(sum[:]) }

func metadata() backup.Manifest {
	return backup.Manifest{FormatVersion: backup.FormatVersion, PanelVersion: "devel+archive-test", SchemaVersion: 19,
		PostgreSQLVersion: "18.7", CreatedAt: time.Date(2026, 12, 2, 12, 0, 0, 0, time.UTC), ControlEpoch: 1,
		RestoreID: "6f1c2b3a-4d5e-4f60-8a7b-9c0d1e2f3a4b"}
}

func memoryPart(name string, value []byte) backup.Part {
	return backup.Part{Name: name, Size: int64(len(value)), Open: func() (io.ReadCloser, error) {
		return io.NopCloser(bytes.NewReader(value)), nil
	}}
}

func sourceParts() []backup.Part {
	return []backup.Part{memoryPart(backup.DatabasePart, []byte("PGDMP-synthetic-database-secret")),
		memoryPart(backup.KEKPart, bytes.Repeat([]byte{0x71}, 32))}
}

func encoded(t *testing.T, a, b *age.X25519Identity) ([]byte, backup.Manifest) {
	t.Helper()
	var dst bytes.Buffer
	m, err := backup.Write(t.Context(), &dst, []string{a.Recipient().String(), b.Recipient().String()}, metadata(), sourceParts())
	if err != nil {
		t.Fatal(err)
	}
	return dst.Bytes(), m
}

func TestArchiveIsIndependentlyReadableByEachRecipient(t *testing.T) {
	a, b, outsider := identities(t)
	ciphertext, manifest := encoded(t, a, b)
	if len(manifest.Parts) != 2 || manifest.Parts[0].Name != backup.DatabasePart || manifest.Parts[1].Name != backup.KEKPart {
		t.Fatal("writer did not record canonical parts")
	}
	if bytes.Contains(ciphertext, []byte("synthetic-database-secret")) || bytes.Contains(ciphertext, bytes.Repeat([]byte{0x71}, 32)) {
		t.Fatal("plaintext reached encrypted output")
	}
	for _, identity := range []*age.X25519Identity{a, b} {
		plain, err := age.Decrypt(bytes.NewReader(ciphertext), identity)
		if err != nil {
			t.Fatal(err)
		}
		tr := tar.NewReader(plain)
		found := map[string][]byte{}
		for {
			header, err := tr.Next()
			if errors.Is(err, io.EOF) {
				break
			}
			if err != nil {
				t.Fatal(err)
			}
			value, err := io.ReadAll(tr)
			if err != nil {
				t.Fatal(err)
			}
			found[header.Name] = value
		}
		if _, err := io.Copy(io.Discard, plain); err != nil {
			t.Fatal(err)
		}
		if string(found[backup.DatabasePart]) != "PGDMP-synthetic-database-secret" || len(found[backup.KEKPart]) != 32 || len(found[backup.ManifestPart]) == 0 {
			t.Fatal("the recipient did not recover every part")
		}
		m, err := backup.Verify(t.Context(), bytes.NewReader(ciphertext), []age.Identity{identity}, digest(ciphertext), t.TempDir())
		if err != nil || len(m.Parts) != 2 || m.SchemaVersion != 19 {
			t.Fatalf("verification: %v", err)
		}
	}
	if _, err := age.Decrypt(bytes.NewReader(ciphertext), outsider); err == nil {
		t.Fatal("an unrelated key decrypted the archive")
	}
}

func TestRecipientsMustBeTwoDistinctPublicX25519Keys(t *testing.T) {
	a, b, _ := identities(t)
	for _, recipients := range [][]string{nil, {a.Recipient().String()}, {a.Recipient().String(), a.Recipient().String()},
		{a.Recipient().String(), "invalid-recipient"}, {a.Recipient().String(), b.String()}} {
		var dst bytes.Buffer
		if err := backup.ValidateRecipients(recipients); !errors.Is(err, backup.ErrRecipients) {
			t.Fatalf("recipient validation: %v", err)
		}
		if _, err := backup.Write(t.Context(), &dst, recipients, metadata(), sourceParts()); err == nil {
			t.Fatal("invalid recipients accepted")
		}
		if dst.Len() != 0 {
			t.Fatal("destination changed before recipients were validated")
		}
	}
	if err := backup.ValidateRecipients([]string{a.Recipient().String(), b.Recipient().String()}); err != nil {
		t.Fatal(err)
	}
}

func TestOptionalCAAndSnapshotFactsRoundTrip(t *testing.T) {
	a, b, _ := identities(t)
	m := metadata()
	m.ChangeHighWater = 71
	m.Nodes = []backup.NodeMark{{NodeID: "2013d845-de1b-49e4-9a93-cbf8d9016752", ControlEpoch: 1,
		CommandHighWater: 17, UsageAckedSeq: 13, UsageCounterEpoch: 2, UsageCollectionID: 8}}
	m.AccessStates = []backup.AccessMark{{EngineInstanceID: "3426b8eb-9399-47ab-ac07-b28cd79d1d6d", Version: 41, AppliedVersion: 39}}
	parts := append(sourceParts(), memoryPart(backup.CAKeyPart, []byte("synthetic-ca-private-key")), memoryPart(backup.CACertPart, []byte("synthetic-ca-certificate")))
	// Sources need not be provided in tar order; the writer canonicalizes them.
	parts[0], parts[3] = parts[3], parts[0]
	var dst bytes.Buffer
	if _, err := backup.Write(t.Context(), &dst, []string{a.Recipient().String(), b.Recipient().String()}, m, parts); err != nil {
		t.Fatal(err)
	}
	got, err := backup.Verify(t.Context(), bytes.NewReader(dst.Bytes()), []age.Identity{a}, digest(dst.Bytes()), t.TempDir())
	if err != nil || len(got.Parts) != 4 || got.Parts[2].Name != backup.CAKeyPart || got.Parts[3].Name != backup.CACertPart ||
		got.ChangeHighWater != 71 || len(got.Nodes) != 1 || got.Nodes[0] != m.Nodes[0] || len(got.AccessStates) != 1 || got.AccessStates[0] != m.AccessStates[0] {
		t.Fatalf("CA and snapshot metadata did not round-trip: %v", err)
	}
}

func TestNodesRequireTheCAInWriteAndVerification(t *testing.T) {
	a, b, _ := identities(t)
	m := metadata()
	m.Nodes = []backup.NodeMark{{NodeID: "2013d845-de1b-49e4-9a93-cbf8d9016752", ControlEpoch: 1}}
	t.Run("write", func(t *testing.T) {
		var dst bytes.Buffer
		if _, err := backup.Write(t.Context(), &dst, []string{a.Recipient().String(), b.Recipient().String()}, m, sourceParts()); !errors.Is(err, backup.ErrArchive) || dst.Len() != 0 {
			t.Fatalf("nodes without CA wrote archive: %v", err)
		}
	})
	t.Run("verify", func(t *testing.T) {
		database, kek := []byte("synthetic-database"), bytes.Repeat([]byte{5}, 32)
		m.Parts = []backup.PartDigest{{Name: backup.DatabasePart, Size: int64(len(database)), SHA256: digest(database)}, {Name: backup.KEKPart, Size: 32, SHA256: digest(kek)}}
		encoded, err := json.Marshal(m)
		if err != nil {
			t.Fatal(err)
		}
		ciphertext := independentArchive(t, a, []item{{backup.DatabasePart, database, 0}, {backup.KEKPart, kek, 0}, {backup.ManifestPart, encoded, 0}}, nil)
		if _, err := backup.Verify(t.Context(), bytes.NewReader(ciphertext), []age.Identity{a}, digest(ciphertext), t.TempDir()); !errors.Is(err, backup.ErrArchive) {
			t.Fatalf("incomplete backup accepted: %v", err)
		}
	})
}

func TestInvalidMetadataAndPartDeclarationsDoNotWrite(t *testing.T) {
	a, b, _ := identities(t)
	recipients := []string{a.Recipient().String(), b.Recipient().String()}
	badMetadata := map[string]func(*backup.Manifest){
		"format":       func(m *backup.Manifest) { m.FormatVersion++ },
		"format_1":     func(m *backup.Manifest) { m.FormatVersion = 1 },
		"restore_id":   func(m *backup.Manifest) { m.RestoreID = "" },
		"restore_form": func(m *backup.Manifest) { m.RestoreID = "6F1C2B3A-4D5E-4F60-8A7B-9C0D1E2F3A4B" },
		"version":      func(m *backup.Manifest) { m.PanelVersion = "" },
		"invalid_utf8": func(m *backup.Manifest) { m.PanelVersion = string([]byte{0xff}) },
		"schema":       func(m *backup.Manifest) { m.SchemaVersion = 0 },
		"epoch":        func(m *backup.Manifest) { m.ControlEpoch = 0 },
		"change_floor": func(m *backup.Manifest) { m.ChangeHighWater = -1 },
		"time":         func(m *backup.Manifest) { m.CreatedAt = time.Time{} },
		"node":         func(m *backup.Manifest) { m.Nodes = []backup.NodeMark{{NodeID: "not-a-node"}} },
		"node_counter": func(m *backup.Manifest) {
			m.Nodes = []backup.NodeMark{{NodeID: "2013d845-de1b-49e4-9a93-cbf8d9016752", UsageCollectionID: -1}}
		},
		"access_counter": func(m *backup.Manifest) {
			m.AccessStates = []backup.AccessMark{{EngineInstanceID: "3426b8eb-9399-47ab-ac07-b28cd79d1d6d", Version: -1}}
		},
		"existing_digests": func(m *backup.Manifest) { m.Parts = []backup.PartDigest{{Name: backup.KEKPart}} },
	}
	for name, mutate := range badMetadata {
		t.Run(name, func(t *testing.T) {
			m := metadata()
			mutate(&m)
			var dst bytes.Buffer
			if _, err := backup.Write(t.Context(), &dst, recipients, m, sourceParts()); err == nil || dst.Len() != 0 {
				t.Fatal("invalid metadata wrote destination bytes")
			}
		})
	}
	badParts := map[string][]backup.Part{
		"missing":        {sourceParts()[0]},
		"duplicate":      {sourceParts()[0], sourceParts()[0]},
		"empty_dump":     {memoryPart(backup.DatabasePart, nil), sourceParts()[1]},
		"short_key":      {sourceParts()[0], memoryPart(backup.KEKPart, make([]byte, 31))},
		"unpaired_ca":    append(sourceParts(), memoryPart(backup.CAKeyPart, []byte("synthetic-key"))),
		"unknown":        {sourceParts()[0], memoryPart("../kek.bin", make([]byte, 32))},
		"missing_opener": {sourceParts()[0], {Name: backup.KEKPart, Size: 32}},
		"oversized":      {{Name: backup.DatabasePart, Size: 64 << 30, Open: func() (io.ReadCloser, error) { t.Fatal("oversized source opened"); return nil, nil }}, sourceParts()[1]},
	}
	for name, parts := range badParts {
		t.Run(name, func(t *testing.T) {
			var dst bytes.Buffer
			if _, err := backup.Write(t.Context(), &dst, recipients, metadata(), parts); err == nil || dst.Len() != 0 {
				t.Fatal("invalid source declaration wrote destination bytes")
			}
		})
	}
}

func TestCorruptTruncatedAppendedAndUntrustedCiphertextIsRejected(t *testing.T) {
	a, b, _ := identities(t)
	good, _ := encoded(t, a, b)
	corrupt := bytes.Clone(good)
	corrupt[len(corrupt)-8] ^= 0x40
	for _, broken := range [][]byte{good[:len(good)-1], corrupt, append(bytes.Clone(good), 0x42), []byte("not an age archive")} {
		if _, err := backup.Verify(t.Context(), bytes.NewReader(broken), []age.Identity{a}, digest(broken), t.TempDir()); !errors.Is(err, backup.ErrArchive) {
			t.Fatalf("bad ciphertext was not rejected: %v", err)
		}
	}
	if _, err := backup.Verify(t.Context(), bytes.NewReader(good), []age.Identity{a}, strings.Repeat("0", 64), t.TempDir()); err == nil {
		t.Fatal("untrusted hash accepted")
	}
	if _, err := backup.Verify(t.Context(), bytes.NewReader(good), []age.Identity{a}, "", t.TempDir()); err == nil {
		t.Fatal("missing trusted hash accepted")
	}
}

type item struct {
	name string
	data []byte
	kind byte
}

func independentArchive(t *testing.T, identity *age.X25519Identity, entries []item, mutate func([]byte) []byte) []byte {
	return independentArchiveWithPAX(t, identity, entries, mutate, false)
}

func independentArchiveWithPAX(t *testing.T, identity *age.X25519Identity, entries []item, mutate func([]byte) []byte, extension bool) []byte {
	t.Helper()
	var plain bytes.Buffer
	tw := tar.NewWriter(&plain)
	for _, entry := range entries {
		kind := entry.kind
		if kind == 0 {
			kind = tar.TypeReg
		}
		size := int64(len(entry.data))
		if kind != tar.TypeReg {
			size = 0
		}
		header := &tar.Header{Name: entry.name, Mode: 0600, Typeflag: kind, Size: size}
		if extension && entry.name == backup.DatabasePart {
			header.Format = tar.FormatPAX
			header.PAXRecords = map[string]string{"comment": "untrusted extension metadata"}
		}
		if err := tw.WriteHeader(header); err != nil {
			t.Fatal(err)
		}
		if size != 0 {
			if _, err := tw.Write(entry.data); err != nil {
				t.Fatal(err)
			}
		}
	}
	if err := tw.Close(); err != nil {
		t.Fatal(err)
	}
	data := plain.Bytes()
	if mutate != nil {
		data = mutate(data)
	}
	var out bytes.Buffer
	w, err := age.Encrypt(&out, identity.Recipient())
	if err != nil {
		t.Fatal(err)
	}
	if _, err := w.Write(data); err != nil {
		t.Fatal(err)
	}
	if err := w.Close(); err != nil {
		t.Fatal(err)
	}
	return out.Bytes()
}

func TestManifestHashesAndStrictArchiveLayoutAreVerified(t *testing.T) {
	a, _, _ := identities(t)
	database, kek := []byte("PGDMP-independent-archive"), bytes.Repeat([]byte{5}, 32)
	m := metadata()
	m.Parts = []backup.PartDigest{{Name: backup.DatabasePart, Size: int64(len(database)), SHA256: digest(database)},
		{Name: backup.KEKPart, Size: 32, SHA256: digest(kek)}}
	encodedManifest, err := json.Marshal(m)
	if err != nil {
		t.Fatal(err)
	}
	base := []item{{backup.DatabasePart, database, 0}, {backup.KEKPart, kek, 0}, {backup.ManifestPart, encodedManifest, 0}}
	good := independentArchive(t, a, base, nil)
	if _, err := backup.Verify(t.Context(), bytes.NewReader(good), []age.Identity{a}, digest(good), t.TempDir()); err != nil {
		t.Fatal("independent valid archive rejected:", err)
	}
	badHash := append([]item(nil), base...)
	badHash[0].data = bytes.Clone(database)
	badHash[0].data[len(database)-1] ^= 0x40
	duplicate := append(append([]item(nil), base[:2]...), base[0], base[2])
	unknown := append(append([]item(nil), base[:2]...), item{"../escaped", []byte("bad"), 0}, base[2])
	symlink := append([]item(nil), base...)
	symlink[1].kind = tar.TypeSymlink
	missingMeta := m
	missingMeta.Parts = append([]backup.PartDigest(nil), m.Parts[:1]...)
	missingManifest, err := json.Marshal(missingMeta)
	if err != nil {
		t.Fatal(err)
	}
	missing := []item{base[0], {backup.ManifestPart, missingManifest, 0}}
	caKey := []byte("synthetic-ca-key")
	unpairedMeta := m
	unpairedMeta.Parts = append(append([]backup.PartDigest(nil), m.Parts...), backup.PartDigest{Name: backup.CAKeyPart, Size: int64(len(caKey)), SHA256: digest(caKey)})
	unpairedManifest, err := json.Marshal(unpairedMeta)
	if err != nil {
		t.Fatal(err)
	}
	unpaired := []item{base[0], base[1], {backup.CAKeyPart, caKey, 0}, {backup.ManifestPart, unpairedManifest, 0}}
	unknownJSON := append([]item(nil), base...)
	unknownJSON[2].data = append([]byte(`{"unexpected":true,`), encodedManifest[1:]...)
	duplicateJSON := append([]item(nil), base...)
	duplicateJSON[2].data = append([]byte(`{"format_version":2,`), encodedManifest[1:]...)
	foldedJSON := append([]item(nil), base...)
	foldedJSON[2].data = append([]byte(`{"FORMAT_VERSION":2,`), encodedManifest[1:]...)
	missingJSON := append([]item(nil), base...)
	missingJSON[2].data = bytes.Replace(encodedManifest, []byte(`"change_high_water":0,`), nil, 1)
	nullJSON := append([]item(nil), base...)
	nullJSON[2].data = bytes.Replace(encodedManifest, []byte(`"change_high_water":0`), []byte(`"change_high_water":null`), 1)
	// ADR-0024 п. 2: a manifest names the restore of the panel it was made
	// from; format 1 had no restore_id and is refused.
	noRestoreJSON := append([]item(nil), base...)
	noRestoreJSON[2].data = bytes.Replace(encodedManifest, []byte(`"restore_id":"6f1c2b3a-4d5e-4f60-8a7b-9c0d1e2f3a4b",`), nil, 1)
	formatOneJSON := append([]item(nil), base...)
	formatOneJSON[2].data = bytes.Replace(encodedManifest, []byte(`"format_version":2,`), []byte(`"format_version":1,`), 1)
	wrongSize := append([]item(nil), base...)
	wrongSize[2].data = bytes.Replace(encodedManifest, []byte(`"size":32`), []byte(`"size":33`), 1)
	wrongName := append([]item(nil), base...)
	wrongName[2].data = bytes.Replace(encodedManifest, []byte(`"name":"database.dump"`), []byte(`"name":"other.dump"`), 1)
	unordered := []item{base[1], base[0], base[2]}
	for name, entries := range map[string][]item{"digest": badHash, "duplicate": duplicate, "path": unknown, "symlink": symlink, "missing": missing,
		"unknown_json": unknownJSON, "duplicate_json": duplicateJSON, "folded_json": foldedJSON, "missing_json": missingJSON, "null_scalar": nullJSON,
		"wrong_size": wrongSize, "wrong_name": wrongName, "order": unordered, "unpaired_ca": unpaired,
		"no_restore_id": noRestoreJSON, "format_1": formatOneJSON} {
		t.Run(name, func(t *testing.T) {
			ciphertext := independentArchive(t, a, entries, nil)
			if _, err := backup.Verify(t.Context(), bytes.NewReader(ciphertext), []age.Identity{a}, digest(ciphertext), t.TempDir()); !errors.Is(err, backup.ErrArchive) {
				t.Fatalf("invalid layout accepted: %v", err)
			}
		})
	}
	for _, alter := range []func([]byte) []byte{
		func(p []byte) []byte { return append(p, []byte("trailing plaintext")...) },
		func(p []byte) []byte { return p[:len(p)-1024] },
		func(p []byte) []byte { p[len(p)-1] = 0x42; return p },
		func(p []byte) []byte { p[512+len(database)] = 0x42; return p },
	} {
		ciphertext := independentArchive(t, a, base, alter)
		if _, err := backup.Verify(t.Context(), bytes.NewReader(ciphertext), []age.Identity{a}, digest(ciphertext), t.TempDir()); err == nil {
			t.Fatal("invalid tar ending accepted")
		}
	}
	withPAX := independentArchiveWithPAX(t, a, base, nil, true)
	if _, err := backup.Verify(t.Context(), bytes.NewReader(withPAX), []age.Identity{a}, digest(withPAX), t.TempDir()); !errors.Is(err, backup.ErrArchive) {
		t.Fatalf("hidden tar extension accepted: %v", err)
	}
}

type terminalReader struct {
	value  []byte
	err    error
	reads  int
	closes int
}

func (r *terminalReader) Read(p []byte) (int, error) {
	r.reads++
	if r.reads != 1 {
		return 0, io.EOF
	}
	return copy(p, r.value), r.err
}
func (r *terminalReader) Close() error { r.closes++; return nil }

func TestSourceReadFailuresStopImmediatelyAndStillClose(t *testing.T) {
	a, b, _ := identities(t)
	recipients := []string{a.Recipient().String(), b.Recipient().String()}
	for name, value := range map[string][]byte{"early": nil, "last_bytes": []byte("dump")} {
		t.Run(name, func(t *testing.T) {
			r := &terminalReader{value: value, err: errors.New("synthetic secret terminal read error")}
			part := backup.Part{Name: backup.DatabasePart, Size: 4, Open: func() (io.ReadCloser, error) { return r, nil }}
			if _, err := backup.Write(t.Context(), io.Discard, recipients, metadata(), []backup.Part{part, sourceParts()[1]}); !errors.Is(err, backup.ErrArchive) {
				t.Fatalf("read failure accepted: %v", err)
			}
			if r.reads != 1 || r.closes != 1 {
				t.Fatalf("reads=%d closes=%d after terminal error", r.reads, r.closes)
			}
		})
	}
}

type closeFailure struct{ io.Reader }

func (closeFailure) Close() error { return errors.New("synthetic secret close error") }

type budgetWriter struct{ remaining int }

func (w *budgetWriter) Write(p []byte) (int, error) {
	if len(p) > w.remaining {
		n := w.remaining
		w.remaining = 0
		return n, io.ErrClosedPipe
	}
	w.remaining -= len(p)
	return len(p), nil
}

func TestCloseAndFinalizationErrorsAreNotSuccess(t *testing.T) {
	a, b, _ := identities(t)
	recipients := []string{a.Recipient().String(), b.Recipient().String()}
	part := backup.Part{Name: backup.DatabasePart, Size: 4, Open: func() (io.ReadCloser, error) { return closeFailure{strings.NewReader("dump")}, nil }}
	if _, err := backup.Write(t.Context(), io.Discard, recipients, metadata(), []backup.Part{part, sourceParts()[1]}); !errors.Is(err, backup.ErrArchive) {
		t.Fatalf("source close error accepted: %v", err)
	}
	good, _ := encoded(t, a, b)
	// Every preceding output byte fits; only completing the age stream fails.
	writer := &budgetWriter{remaining: len(good) - 1}
	if _, err := backup.Write(t.Context(), writer, recipients, metadata(), sourceParts()); !errors.Is(err, backup.ErrArchive) {
		t.Fatalf("incomplete encrypted output accepted: %v", err)
	}
	if writer.remaining != 0 {
		t.Fatal("fixture did not reach its final output byte")
	}
}

type observingReader struct {
	reader     io.Reader
	beforeRead func()
}

func (r observingReader) Read(p []byte) (int, error) { r.beforeRead(); return r.reader.Read(p) }

func TestVerificationSpoolIsPrivateCiphertextAndAlwaysRemoved(t *testing.T) {
	a, b, _ := identities(t)
	var dst bytes.Buffer
	parts := sourceParts()
	parts[0] = memoryPart(backup.DatabasePart, bytes.Repeat([]byte("synthetic-unencrypted-marker"), 8192))
	if _, err := backup.Write(t.Context(), &dst, []string{a.Recipient().String(), b.Recipient().String()}, metadata(), parts); err != nil {
		t.Fatal(err)
	}
	good := dst.Bytes()
	for _, damaged := range []bool{false, true} {
		temp := t.TempDir()
		ciphertext := bytes.Clone(good)
		if damaged {
			ciphertext[len(ciphertext)-1] ^= 0x40
		}
		sawCiphertext := false
		input := observingReader{reader: bytes.NewReader(ciphertext), beforeRead: func() {
			files, err := os.ReadDir(temp)
			if err != nil || len(files) != 1 {
				t.Fatalf("expected one ciphertext spool: %v", err)
			}
			info, err := files[0].Info()
			if err != nil {
				t.Fatal(err)
			}
			// Windows reports the read-only attribute, not POSIX access bits.
			if !info.Mode().IsRegular() || (runtime.GOOS != "windows" && info.Mode().Perm() != 0600) {
				t.Fatalf("unexpected spool mode: %v", info.Mode())
			}
			value, err := os.ReadFile(temp + "/" + files[0].Name())
			if err != nil {
				t.Fatal(err)
			}
			if len(value) > len(ciphertext) || !bytes.Equal(value, ciphertext[:len(value)]) {
				t.Fatal("plaintext or foreign bytes in spool")
			}
			if len(value) > 0 {
				sawCiphertext = true
			}
		}}
		_, err := backup.Verify(t.Context(), input, []age.Identity{a}, digest(ciphertext), temp)
		if (err != nil) != damaged {
			t.Fatalf("verification result: %v", err)
		}
		if !sawCiphertext {
			t.Fatal("fixture did not inspect buffered ciphertext")
		}
		files, err := os.ReadDir(temp)
		if err != nil || len(files) != 0 {
			t.Fatalf("spool survived verification: %v", err)
		}
	}
}

func TestCancellationDuringInputStopsWriteAndVerification(t *testing.T) {
	a, b, _ := identities(t)
	recipients := []string{a.Recipient().String(), b.Recipient().String()}
	ctx, cancel := context.WithCancel(t.Context())
	r := observingReader{reader: strings.NewReader("dump"), beforeRead: cancel}
	part := backup.Part{Name: backup.DatabasePart, Size: 4, Open: func() (io.ReadCloser, error) { return io.NopCloser(r), nil }}
	if _, err := backup.Write(ctx, io.Discard, recipients, metadata(), []backup.Part{part, sourceParts()[1]}); !errors.Is(err, context.Canceled) {
		t.Fatalf("write did not stop: %v", err)
	}
	good, _ := encoded(t, a, b)
	ctx, cancel = context.WithCancel(t.Context())
	temp := t.TempDir()
	input := observingReader{reader: bytes.NewReader(good), beforeRead: cancel}
	if _, err := backup.Verify(ctx, input, []age.Identity{a}, digest(good), temp); !errors.Is(err, context.Canceled) {
		t.Fatalf("verification did not stop: %v", err)
	}
	files, err := os.ReadDir(temp)
	if err != nil || len(files) != 0 {
		t.Fatalf("spool survived cancellation: %v", err)
	}
}

type brokenReader struct{}

func (brokenReader) Read([]byte) (int, error) {
	return 0, errors.New("synthetic private input failure")
}
func (brokenReader) Close() error { return nil }

type brokenWriter struct{}

func (brokenWriter) Write([]byte) (int, error) { return 0, errors.New("synthetic output failure") }

func TestArchiveFailuresAndCancellationDoNotBecomeBackups(t *testing.T) {
	a, b, _ := identities(t)
	recipients := []string{a.Recipient().String(), b.Recipient().String()}
	for _, broken := range []backup.Part{
		{Name: backup.DatabasePart, Size: 9, Open: func() (io.ReadCloser, error) { return brokenReader{}, nil }},
		{Name: backup.DatabasePart, Size: 100, Open: func() (io.ReadCloser, error) { return io.NopCloser(strings.NewReader("short")), nil }},
		{Name: backup.DatabasePart, Size: 2, Open: func() (io.ReadCloser, error) { return io.NopCloser(strings.NewReader("too long")), nil }},
		{Name: backup.DatabasePart, Size: 9, Open: func() (io.ReadCloser, error) { return nil, errors.New("private open failure") }},
	} {
		var dst bytes.Buffer
		if _, err := backup.Write(t.Context(), &dst, recipients, metadata(), []backup.Part{broken, sourceParts()[1]}); err == nil {
			t.Fatal("failed source became a backup")
		}
	}
	if _, err := backup.Write(t.Context(), brokenWriter{}, recipients, metadata(), sourceParts()); err == nil {
		t.Fatal("failed writer accepted")
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := backup.Write(ctx, io.Discard, recipients, metadata(), sourceParts()); err == nil {
		t.Fatal("cancelled backup accepted")
	}
	good, _ := encoded(t, a, b)
	temp := t.TempDir()
	if _, err := backup.Verify(ctx, bytes.NewReader(good), []age.Identity{a}, digest(good), temp); err == nil {
		t.Fatal("cancelled verification accepted")
	}
	files, err := os.ReadDir(temp)
	if err != nil {
		t.Fatal(err)
	}
	if len(files) != 0 {
		t.Fatal("verification leaked a temporary file")
	}
}
