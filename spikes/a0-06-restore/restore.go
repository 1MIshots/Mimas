// Package restore is an isolated A0 experiment, not a production backup tool.
package restore

import (
	"archive/tar"
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"
)

var (
	ErrInvalid = errors.New("invalid backup")
	ErrDecrypt = errors.New("backup authentication or decryption failed")
	ErrExists  = errors.New("backup output already exists")
)

const PanelVersion = "a0-restore-v1"
const maxPart = 16 << 20
const maxArchive = 64 << 20

var partNames = []string{"db.dump", "keys/kek", "state/quota.json"}

type Metadata struct {
	PanelVersion  string    `json:"panel_version"`
	SchemaVersion int       `json:"schema_version"`
	PostgresMajor int       `json:"postgres_major"`
	ControlEpoch  uint64    `json:"control_epoch"`
	CreatedAt     time.Time `json:"created_at"`
}

type Manifest struct {
	Format int `json:"format"`
	Metadata
	Files map[string]string `json:"files"`
}

// RestoreVerified additionally anchors the ciphertext to a digest obtained
// from a separate trusted inventory, never from the archive being restored.
func RestoreVerified(ctx context.Context, ageBinary, input, identity, parent, trustedSHA256 string) (string, Manifest, error) {
	digest, err := hex.DecodeString(trustedSHA256)
	if err != nil || len(digest) != sha256.Size {
		return "", Manifest{}, ErrInvalid
	}
	if ctx.Err() != nil {
		return "", Manifest{}, ctx.Err()
	}
	stage, err := os.MkdirTemp(parent, ".mimas-verify-")
	if err != nil {
		return "", Manifest{}, ErrInvalid
	}
	defer os.RemoveAll(stage)
	source, err := os.Open(input)
	if err != nil {
		return "", Manifest{}, ErrInvalid
	}
	defer source.Close()
	info, err := source.Stat()
	if err != nil || !info.Mode().IsRegular() {
		return "", Manifest{}, ErrInvalid
	}
	path := filepath.Join(stage, "ciphertext.age")
	copyFile, err := os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		return "", Manifest{}, ErrInvalid
	}
	hash := sha256.New()
	const ciphertextLimit = maxArchive + (1 << 20)
	n, err := io.Copy(io.MultiWriter(copyFile, hash), io.LimitReader(source, ciphertextLimit+1))
	closeErr := copyFile.Close()
	if err != nil || closeErr != nil || n > ciphertextLimit || !bytes.Equal(hash.Sum(nil), digest) {
		return "", Manifest{}, ErrInvalid
	}
	if ctx.Err() != nil {
		return "", Manifest{}, ctx.Err()
	}
	// Decrypt the same private copy that was hashed, not the mutable source path.
	return Restore(ctx, ageBinary, path, identity, parent)
}

// Create encrypts a manifest, database dump, KEK and quota snapshot to at
// least two independent age X25519 recipients. Existing outputs are preserved.
func Create(ctx context.Context, ageBinary, output string, recipients []string, metadata Metadata, files map[string][]byte) error {
	if !validMetadata(metadata) || !validFiles(files) {
		return ErrInvalid
	}
	unique := map[string]bool{}
	for _, recipient := range recipients {
		if !strings.HasPrefix(recipient, "age1") || strings.ContainsAny(recipient, " \t\r\n") {
			return ErrInvalid
		}
		unique[recipient] = true
	}
	if len(unique) < 2 {
		return ErrInvalid
	}
	if _, err := os.Lstat(output); err == nil {
		return ErrExists
	} else if !os.IsNotExist(err) {
		return ErrInvalid
	}
	stage, err := os.MkdirTemp(filepath.Dir(output), ".mimas-backup-")
	if err != nil {
		return ErrInvalid
	}
	defer os.RemoveAll(stage)
	manifest := Manifest{Format: 1, Metadata: metadata, Files: map[string]string{}}
	for name, data := range files {
		sum := sha256.Sum256(data)
		manifest.Files[name] = hex.EncodeToString(sum[:])
	}
	manifestBytes, err := json.Marshal(manifest)
	if err != nil {
		return ErrInvalid
	}
	plainPath := filepath.Join(stage, "payload.tar")
	plain, err := os.OpenFile(plainPath, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
	if err != nil {
		return ErrInvalid
	}
	tw := tar.NewWriter(plain)
	writePart := func(name string, data []byte) error {
		if err := tw.WriteHeader(&tar.Header{Name: name, Mode: 0600, Size: int64(len(data)), Typeflag: tar.TypeReg}); err != nil {
			return err
		}
		_, err := tw.Write(data)
		return err
	}
	err = writePart("manifest.json", manifestBytes)
	for _, name := range partNames {
		if err == nil {
			err = writePart(name, files[name])
		}
	}
	if closeErr := tw.Close(); err == nil {
		err = closeErr
	}
	if syncErr := plain.Sync(); err == nil {
		err = syncErr
	}
	if closeErr := plain.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
		return ErrInvalid
	}
	recipientPath := filepath.Join(stage, "recipients.txt")
	if os.WriteFile(recipientPath, []byte(strings.Join(recipients, "\n")+"\n"), 0600) != nil {
		return ErrInvalid
	}
	cipherPath := filepath.Join(stage, "encrypted")
	cipher, err := os.OpenFile(cipherPath, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
	if err != nil {
		return ErrInvalid
	}
	cmd := exec.CommandContext(ctx, ageBinary, "--encrypt", "-R", recipientPath, plainPath)
	cmd.Stdout = cipher
	cmd.Stderr = io.Discard
	err = cmd.Run()
	if syncErr := cipher.Sync(); err == nil {
		err = syncErr
	}
	if closeErr := cipher.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
		return fmt.Errorf("%w: encryption did not complete", ErrInvalid)
	}
	// Same filesystem; Link publishes atomically without replacing any existing
	// name, even if another writer creates it after the preflight check.
	if err := os.Link(cipherPath, output); err != nil {
		if os.IsExist(err) {
			return ErrExists
		}
		return ErrInvalid
	}
	return nil
}

// Restore is the low-level archive experiment: age integrity is not sender
// authentication. Callers executing a dump must use RestoreVerified with an
// external trusted digest. This function never executes SQL or restores in place.
func Restore(ctx context.Context, ageBinary, input, identity, parent string) (string, Manifest, error) {
	stage, err := os.MkdirTemp(parent, ".mimas-restore-")
	if err != nil {
		return "", Manifest{}, ErrInvalid
	}
	complete := false
	defer func() {
		if !complete {
			os.RemoveAll(stage)
		}
	}()
	plainPath := filepath.Join(stage, "payload.tar")
	plain, err := os.OpenFile(plainPath, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
	if err != nil {
		return "", Manifest{}, ErrInvalid
	}
	limited := &boundedWriter{writer: plain, remaining: maxArchive}
	cmd := exec.CommandContext(ctx, ageBinary, "--decrypt", "-i", identity, input)
	cmd.Stdout = limited
	cmd.Stderr = io.Discard
	err = cmd.Run()
	closeErr := plain.Close()
	// age streams authenticated chunks. Early plaintext is still private
	// staging until the command successfully authenticates the final chunk.
	if err != nil || closeErr != nil {
		return "", Manifest{}, ErrDecrypt
	}
	manifest, files, err := readArchive(plainPath)
	if err != nil {
		return "", Manifest{}, err
	}
	for _, dir := range []string{"keys", "state"} {
		if os.Mkdir(filepath.Join(stage, dir), 0700) != nil {
			return "", Manifest{}, ErrInvalid
		}
	}
	for _, name := range partNames {
		if os.WriteFile(filepath.Join(stage, filepath.FromSlash(name)), files[name], 0600) != nil {
			return "", Manifest{}, ErrInvalid
		}
	}
	metadata, _ := json.Marshal(manifest)
	if os.WriteFile(filepath.Join(stage, "manifest.json"), metadata, 0600) != nil {
		return "", Manifest{}, ErrInvalid
	}
	marker, _ := json.Marshal(struct {
		Mode         string `json:"mode"`
		ControlEpoch uint64 `json:"control_epoch"`
	}{"recovery", manifest.ControlEpoch})
	if os.WriteFile(filepath.Join(stage, "RECOVERY.json"), marker, 0600) != nil {
		return "", Manifest{}, ErrInvalid
	}
	if os.Remove(plainPath) != nil {
		return "", Manifest{}, ErrInvalid
	}
	complete = true
	return stage, manifest, nil
}

func validMetadata(m Metadata) bool {
	return m.PanelVersion == PanelVersion && m.SchemaVersion == 1 && m.PostgresMajor == 18 && m.ControlEpoch > 0 && !m.CreatedAt.IsZero()
}

func validFiles(files map[string][]byte) bool {
	if len(files) != len(partNames) {
		return false
	}
	for _, name := range partNames {
		data, ok := files[name]
		if !ok || len(data) == 0 || len(data) > maxPart {
			return false
		}
	}
	return len(files["keys/kek"]) == 32 && json.Valid(files["state/quota.json"])
}

type boundedWriter struct {
	writer    io.Writer
	remaining int64
}

func (w *boundedWriter) Write(p []byte) (int, error) {
	if int64(len(p)) > w.remaining {
		return 0, ErrInvalid
	}
	n, err := w.writer.Write(p)
	w.remaining -= int64(n)
	return n, err
}

func readArchive(path string) (Manifest, map[string][]byte, error) {
	f, err := os.Open(path)
	if err != nil {
		return Manifest{}, nil, ErrInvalid
	}
	defer f.Close()
	tr := tar.NewReader(f)
	files := map[string][]byte{}
	for {
		h, err := tr.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			return Manifest{}, nil, ErrInvalid
		}
		allowed := h.Name == "manifest.json"
		for _, name := range partNames {
			allowed = allowed || h.Name == name
		}
		if !allowed || h.Typeflag != tar.TypeReg || h.Size < 0 || h.Size > maxPart || len(files) >= 4 {
			return Manifest{}, nil, ErrInvalid
		}
		if _, duplicate := files[h.Name]; duplicate {
			return Manifest{}, nil, ErrInvalid
		}
		if h.Name == "manifest.json" && h.Size > 64<<10 {
			return Manifest{}, nil, ErrInvalid
		}
		data, err := io.ReadAll(tr)
		if err != nil {
			return Manifest{}, nil, ErrInvalid
		}
		files[h.Name] = data
	}
	tail, err := io.ReadAll(f)
	if err != nil || len(bytes.Trim(tail, "\x00")) != 0 {
		return Manifest{}, nil, ErrInvalid
	}
	var manifest Manifest
	decoder := json.NewDecoder(bytes.NewReader(files["manifest.json"]))
	decoder.DisallowUnknownFields()
	if decoder.Decode(&manifest) != nil || decoder.Decode(new(any)) != io.EOF || manifest.Format != 1 || !validMetadata(manifest.Metadata) || len(manifest.Files) != 3 {
		return Manifest{}, nil, ErrInvalid
	}
	delete(files, "manifest.json")
	if !validFiles(files) {
		return Manifest{}, nil, ErrInvalid
	}
	for _, name := range partNames {
		sum := sha256.Sum256(files[name])
		if manifest.Files[name] != hex.EncodeToString(sum[:]) {
			return Manifest{}, nil, ErrInvalid
		}
	}
	return manifest, files, nil
}
