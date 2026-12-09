package backup

import (
	"archive/tar"
	"bytes"
	"context"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"io"
	"os"
	"regexp"
	"sort"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"filippo.io/age"
)

const (
	archiveMaxCiphertext = int64(64) << 30
	// Space for age's chunk tags, recipient headers and tar metadata.
	archiveMaxPlaintext = archiveMaxCiphertext - (int64(64) << 20)
	archiveMaxManifest  = 128 << 10
	archiveMaxSecret    = 1 << 20
)

var archiveUUID = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)

func archiveRecipients(recipients []string) ([]age.Recipient, error) {
	if len(recipients) < 2 || len(recipients) > 1024 {
		return nil, ErrRecipients
	}
	seen := make(map[string]bool, len(recipients))
	out := make([]age.Recipient, 0, len(recipients))
	for _, value := range recipients {
		if len(value) > 128 {
			return nil, ErrRecipients
		}
		key, err := age.ParseX25519Recipient(value)
		if err != nil || seen[key.String()] {
			return nil, ErrRecipients
		}
		seen[key.String()] = true
		out = append(out, key)
	}
	return out, nil
}

// ValidateRecipients rejects private keys, duplicate recipients and unsupported
// key types without including the supplied value in an error.
func ValidateRecipients(recipients []string) error {
	_, err := archiveRecipients(recipients)
	return err
}

func archiveText(value string, limit int) bool {
	if value == "" || len(value) > limit || !utf8.ValidString(value) {
		return false
	}
	for _, r := range value {
		if unicode.IsControl(r) {
			return false
		}
	}
	return true
}

func archiveManifestValid(m Manifest) bool {
	if m.FormatVersion != FormatVersion || !archiveText(m.PanelVersion, 256) ||
		!archiveText(m.PostgreSQLVersion, 128) || m.SchemaVersion < 1 || m.ControlEpoch < 1 ||
		m.ChangeHighWater < 0 || !archiveUUID.MatchString(m.RestoreID) || m.CreatedAt.IsZero() || m.CreatedAt.Year() < 1 || m.CreatedAt.Year() > 9999 ||
		len(m.Nodes) > 1024 || len(m.AccessStates) > 4096 {
		return false
	}
	seen := map[string]bool{}
	for _, n := range m.Nodes {
		if !archiveUUID.MatchString(n.NodeID) || seen[n.NodeID] || n.ControlEpoch < 0 || n.CommandHighWater < 0 ||
			n.UsageAckedSeq < 0 || n.UsageCounterEpoch < 0 || n.UsageCollectionID < 0 {
			return false
		}
		seen[n.NodeID] = true
	}
	seen = map[string]bool{}
	for _, a := range m.AccessStates {
		if !archiveUUID.MatchString(a.EngineInstanceID) || seen[a.EngineInstanceID] || a.Version < 0 || a.AppliedVersion < 0 {
			return false
		}
		seen[a.EngineInstanceID] = true
	}
	return true
}

func archivePartOrder(name string) int {
	switch name {
	case DatabasePart:
		return 0
	case KEKPart:
		return 1
	case CAKeyPart:
		return 2
	case CACertPart:
		return 3
	case ManifestPart:
		return 4
	default:
		return -1
	}
}

func archivePartSize(name string, size int64) bool {
	switch name {
	case DatabasePart:
		return size > 0 && size <= archiveMaxPlaintext
	case KEKPart:
		return size == 32
	case CAKeyPart, CACertPart:
		return size > 0 && size <= archiveMaxSecret
	case ManifestPart:
		return size > 0 && size <= archiveMaxManifest
	default:
		return false
	}
}

func archivePartsValid(parts []Part) bool {
	if len(parts) != 2 && len(parts) != 4 {
		return false
	}
	seen := map[string]bool{}
	var total int64
	for _, p := range parts {
		if p.Open == nil || !archivePartSize(p.Name, p.Size) || p.Name == ManifestPart || seen[p.Name] {
			return false
		}
		seen[p.Name] = true
		total += p.Size + 1024
	}
	return total <= archiveMaxPlaintext-archiveMaxManifest-2048 && seen[DatabasePart] && seen[KEKPart] && seen[CAKeyPart] == seen[CACertPart]
}

type archiveContextReader struct {
	ctx    context.Context
	reader io.Reader
	empty  int
}

func (r *archiveContextReader) Read(p []byte) (int, error) {
	if err := r.ctx.Err(); err != nil {
		return 0, err
	}
	n, err := r.reader.Read(p)
	if n == 0 && err == nil {
		r.empty++
		if r.empty >= 100 {
			return 0, io.ErrNoProgress
		}
	} else {
		r.empty = 0
	}
	return n, err
}

type archiveBoundWriter struct {
	writer io.Writer
	left   int64
}

func (w *archiveBoundWriter) Write(p []byte) (int, error) {
	if int64(len(p)) > w.left {
		return 0, ErrArchive
	}
	n, err := w.writer.Write(p)
	w.left -= int64(n)
	if err == nil && n != len(p) {
		err = io.ErrShortWrite
	}
	return n, err
}

func archiveFailure(ctx context.Context) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	return ErrArchive
}

// Write serializes known-size parts and their computed hashes as tar under age.
// It never closes dst and never writes plaintext temporary files.
func Write(ctx context.Context, dst io.Writer, recipients []string, manifest Manifest, parts []Part) (Manifest, error) {
	parsed, err := archiveRecipients(recipients)
	if err != nil {
		return Manifest{}, err
	}
	if !archiveManifestValid(manifest) || len(manifest.Parts) != 0 || !archivePartsValid(parts) || dst == nil {
		return Manifest{}, ErrArchive
	}
	if len(manifest.Nodes) > 0 && len(parts) != 4 {
		return Manifest{}, ErrArchive
	}
	if err := ctx.Err(); err != nil {
		return Manifest{}, err
	}
	manifest.CreatedAt = manifest.CreatedAt.UTC()
	ordered := append([]Part(nil), parts...)
	sort.Slice(ordered, func(i, j int) bool { return archivePartOrder(ordered[i].Name) < archivePartOrder(ordered[j].Name) })
	encrypted, err := age.Encrypt(&archiveBoundWriter{writer: dst, left: archiveMaxCiphertext}, parsed...)
	if err != nil {
		return Manifest{}, archiveFailure(ctx)
	}
	tarWriter := tar.NewWriter(encrypted)
	for _, p := range ordered {
		if err := ctx.Err(); err != nil {
			return Manifest{}, err
		}
		r, err := p.Open()
		if err != nil || r == nil {
			if r != nil {
				_ = r.Close()
			}
			return Manifest{}, ErrArchive
		}
		header := &tar.Header{Name: p.Name, Mode: 0600, Typeflag: tar.TypeReg, Size: p.Size, ModTime: manifest.CreatedAt.Truncate(time.Second), Format: tar.FormatGNU}
		if err := tarWriter.WriteHeader(header); err != nil {
			_ = r.Close()
			return Manifest{}, archiveFailure(ctx)
		}
		h := sha256.New()
		input := &archiveContextReader{ctx: ctx, reader: r}
		// One extra byte detects overlong streams. CopyN(size) would discard a
		// terminal read error returned alongside the last expected bytes.
		n, copyErr := io.Copy(io.MultiWriter(tarWriter, h), io.LimitReader(input, p.Size+1))
		closeErr := r.Close()
		if copyErr != nil || n != p.Size || closeErr != nil {
			return Manifest{}, archiveFailure(ctx)
		}
		manifest.Parts = append(manifest.Parts, PartDigest{Name: p.Name, Size: n, SHA256: hex.EncodeToString(h.Sum(nil))})
	}
	data, err := json.Marshal(manifest)
	if err != nil || len(data) > archiveMaxManifest {
		return Manifest{}, ErrArchive
	}
	if err := tarWriter.WriteHeader(&tar.Header{Name: ManifestPart, Mode: 0600, Typeflag: tar.TypeReg, Size: int64(len(data)), ModTime: manifest.CreatedAt.Truncate(time.Second), Format: tar.FormatGNU}); err != nil {
		return Manifest{}, archiveFailure(ctx)
	}
	if _, err := tarWriter.Write(data); err != nil {
		return Manifest{}, archiveFailure(ctx)
	}
	if err := tarWriter.Close(); err != nil {
		return Manifest{}, archiveFailure(ctx)
	}
	if err := encrypted.Close(); err != nil {
		return Manifest{}, archiveFailure(ctx)
	}
	if err := ctx.Err(); err != nil {
		return Manifest{}, err
	}
	return manifest, nil
}

// Verify authenticates the complete age stream before parsing any tar header.
// The only temporary file contains ciphertext, is opened once and stays private.
func Verify(ctx context.Context, src io.Reader, identities []age.Identity, expectedSHA256, tempDir string) (Manifest, error) {
	return verifyArchive(ctx, src, identities, expectedSHA256, tempDir, nil)
}

func verifyArchive(ctx context.Context, src io.Reader, identities []age.Identity, expectedSHA256, tempDir string, use func(Manifest, io.Reader) error) (Manifest, error) {
	want, err := hex.DecodeString(expectedSHA256)
	if err != nil || len(want) != sha256.Size || len(identities) == 0 || len(identities) > 1024 || src == nil {
		return Manifest{}, ErrArchive
	}
	for _, identity := range identities {
		key, ok := identity.(*age.X25519Identity)
		if !ok || key == nil {
			return Manifest{}, ErrArchive
		}
	}
	if err := ctx.Err(); err != nil {
		return Manifest{}, err
	}
	spool, err := os.CreateTemp(tempDir, "mimas-verify-*.age")
	if err != nil {
		return Manifest{}, ErrArchive
	}
	defer func() { _ = spool.Close(); _ = os.Remove(spool.Name()) }()
	h := sha256.New()
	n, err := io.Copy(io.MultiWriter(spool, h), io.LimitReader(&archiveContextReader{ctx: ctx, reader: src}, archiveMaxCiphertext+1))
	if err != nil || n > archiveMaxCiphertext || subtle.ConstantTimeCompare(want, h.Sum(nil)) != 1 {
		return Manifest{}, archiveFailure(ctx)
	}
	if _, err := spool.Seek(0, io.SeekStart); err != nil {
		return Manifest{}, ErrArchive
	}
	plain, err := age.Decrypt(spool, identities...)
	if err != nil {
		return Manifest{}, ErrArchive
	}
	// EOF of the entire decrypted stream validates the final age chunk.
	n, err = io.Copy(io.Discard, io.LimitReader(&archiveContextReader{ctx: ctx, reader: plain}, archiveMaxPlaintext+1))
	if err != nil || n > archiveMaxPlaintext {
		return Manifest{}, archiveFailure(ctx)
	}
	if _, err := spool.Seek(0, io.SeekStart); err != nil {
		return Manifest{}, ErrArchive
	}
	plain, err = age.Decrypt(spool, identities...)
	if err != nil {
		return Manifest{}, ErrArchive
	}
	manifest, err := archiveReadTar(ctx, plain)
	if err != nil {
		return Manifest{}, archiveFailure(ctx)
	}
	if use != nil {
		// Use the very same private ciphertext after the complete validation.
		if _, err := spool.Seek(0, io.SeekStart); err != nil {
			return Manifest{}, ErrArchive
		}
		plain, err := age.Decrypt(spool, identities...)
		if err != nil {
			return Manifest{}, ErrArchive
		}
		if err := use(manifest, plain); err != nil {
			return Manifest{}, err
		}
	}
	return manifest, nil
}

// Raw header gating rejects extension records before archive/tar could parse
// their data. Each regular member is then decoded by the standard tar parser.
func archiveReadTar(ctx context.Context, source io.Reader) (Manifest, error) {
	plain := &archiveContextReader{ctx: ctx, reader: source}
	seen := map[string]bool{}
	var actual []PartDigest
	var encoded []byte
	lastOrder := -1
	for {
		var block [512]byte
		if _, err := io.ReadFull(plain, block[:]); err != nil {
			return Manifest{}, ErrArchive
		}
		if archiveZero(block[:]) {
			if _, err := io.ReadFull(plain, block[:]); err != nil || !archiveZero(block[:]) {
				return Manifest{}, ErrArchive
			}
			var extra [1]byte
			if _, err := io.ReadFull(plain, extra[:]); err != io.EOF {
				return Manifest{}, ErrArchive
			}
			break
		}
		if block[156] != tar.TypeReg && block[156] != tar.TypeRegA {
			return Manifest{}, ErrArchive
		}
		tr := tar.NewReader(io.MultiReader(bytes.NewReader(block[:]), plain))
		header, err := tr.Next()
		if err != nil || header.Typeflag != tar.TypeReg || header.Linkname != "" {
			return Manifest{}, ErrArchive
		}
		order := archivePartOrder(header.Name)
		if order < 0 || order <= lastOrder || seen[header.Name] || !archivePartSize(header.Name, header.Size) {
			return Manifest{}, ErrArchive
		}
		seen[header.Name] = true
		lastOrder = order
		if header.Name == ManifestPart {
			encoded, err = io.ReadAll(io.LimitReader(tr, archiveMaxManifest+1))
			if err != nil || int64(len(encoded)) != header.Size || len(encoded) > archiveMaxManifest {
				return Manifest{}, ErrArchive
			}
		} else {
			h := sha256.New()
			n, err := io.Copy(h, tr)
			if err != nil || n != header.Size {
				return Manifest{}, ErrArchive
			}
			actual = append(actual, PartDigest{Name: header.Name, Size: n, SHA256: hex.EncodeToString(h.Sum(nil))})
		}
		padding := (512 - header.Size%512) % 512
		var pad [512]byte
		if _, err := io.ReadFull(plain, pad[:padding]); err != nil || !archiveZero(pad[:padding]) {
			return Manifest{}, ErrArchive
		}
	}
	if !seen[DatabasePart] || !seen[KEKPart] || !seen[ManifestPart] || seen[CAKeyPart] != seen[CACertPart] {
		return Manifest{}, ErrArchive
	}
	var manifest Manifest
	if !archiveJSON(encoded) {
		return Manifest{}, ErrArchive
	}
	decoder := json.NewDecoder(bytes.NewReader(encoded))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&manifest); err != nil || !archiveManifestValid(manifest) {
		return Manifest{}, ErrArchive
	}
	if len(manifest.Nodes) > 0 && !seen[CAKeyPart] {
		return Manifest{}, ErrArchive
	}
	var trailing any
	if decoder.Decode(&trailing) != io.EOF || len(manifest.Parts) != len(actual) {
		return Manifest{}, ErrArchive
	}
	for i, part := range actual {
		recorded := manifest.Parts[i]
		if part.Name != recorded.Name || part.Size != recorded.Size || part.SHA256 != recorded.SHA256 {
			return Manifest{}, ErrArchive
		}
	}
	return manifest, nil
}

func archiveZero(value []byte) bool {
	for _, b := range value {
		if b != 0 {
			return false
		}
	}
	return true
}

// The typed decoder rejects unknown fields; this bounded token walk rejects
// duplicate members too, so no parser can choose a different manifest value.
func archiveJSON(value []byte) bool {
	decoder := json.NewDecoder(bytes.NewReader(value))
	decoder.UseNumber()
	var object func(int) bool
	object = func(depth int) bool {
		if depth > 16 {
			return false
		}
		token, err := decoder.Token()
		if err != nil {
			return false
		}
		delim, compound := token.(json.Delim)
		if !compound {
			return true
		}
		switch delim {
		case '{':
			seen := map[string]bool{}
			for decoder.More() {
				name, err := decoder.Token()
				key, ok := name.(string)
				if err != nil || !ok || seen[key] {
					return false
				}
				seen[key] = true
				if !object(depth + 1) {
					return false
				}
			}
			end, err := decoder.Token()
			return err == nil && end == json.Delim('}')
		case '[':
			for decoder.More() {
				if !object(depth + 1) {
					return false
				}
			}
			end, err := decoder.Token()
			return err == nil && end == json.Delim(']')
		default:
			return false
		}
	}
	if !object(0) {
		return false
	}
	_, err := decoder.Token()
	if err != io.EOF || !utf8.Valid(value) || !strings.HasPrefix(strings.TrimSpace(string(value)), "{") {
		return false
	}
	// encoding/json normally matches field names without regard to case and
	// fills missing fields with zero. A versioned manifest allows neither.
	root, ok := archiveJSONFields(value, "format_version", "panel_version", "schema_version", "postgresql_version",
		"created_at", "restore_id", "control_epoch", "change_high_water", "nodes", "access_states", "parts")
	if !ok {
		return false
	}
	for name, fields := range map[string][]string{
		"nodes":         {"node_id", "control_epoch", "command_high_water", "usage_acked_seq", "usage_counter_epoch", "usage_collection_id"},
		"access_states": {"engine_instance_id", "version", "applied_version"},
		"parts":         {"name", "size", "sha256"},
	} {
		var entries []json.RawMessage
		if err := json.Unmarshal(root[name], &entries); err != nil {
			return false
		}
		for _, entry := range entries {
			if _, ok := archiveJSONFields(entry, fields...); !ok {
				return false
			}
		}
	}
	return true
}

func archiveJSONFields(value []byte, fields ...string) (map[string]json.RawMessage, bool) {
	var object map[string]json.RawMessage
	if err := json.Unmarshal(value, &object); err != nil || len(object) != len(fields) {
		return nil, false
	}
	for _, field := range fields {
		value, ok := object[field]
		if !ok || (field != "nodes" && field != "access_states" && bytes.Equal(bytes.TrimSpace(value), []byte("null"))) {
			return nil, false
		}
	}
	return object, true
}
