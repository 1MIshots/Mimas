package backup

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"time"
)

// DeliveryMaxBytes is the inclusive file limit specified by ADR-0029.
const DeliveryMaxBytes int64 = 50_000_000

type DeliveryMode string

const (
	DeliveryArchive      DeliveryMode = "archive"
	DeliveryMetadataOnly DeliveryMode = "metadata_only"
)

var (
	ErrDeliverySource = errors.New("backup delivery requires a successful backup publication")
	ErrDeliveryVerify = errors.New("published backup is unavailable or does not match its recorded size and checksum")
)

// DeliveryMetadata contains only fields permitted to leave the panel under
// ADR-0029. SHA256 covers all ciphertext bytes, not a manifest part.
type DeliveryMetadata struct {
	Name      string
	CreatedAt time.Time
	Size      int64
	SHA256    string
	Mode      DeliveryMode
}

type deliveryPublication struct {
	path, name string
	createdAt  time.Time
	archive    archivePublication
}

// The local backup always uses the operator's original path. An absolute
// delivery lookup is kept only if lexical normalization still points at the
// published file (for example, a symlink followed by .. may resolve elsewhere).
func bindDeliveryPublication(path, name string, createdAt time.Time, published archivePublication) deliveryPublication {
	absolute, err := filepath.Abs(path)
	if err != nil {
		return deliveryPublication{}
	}
	root, err := os.OpenRoot(filepath.Dir(absolute))
	if err != nil {
		return deliveryPublication{}
	}
	defer root.Close()
	info, err := root.Lstat(filepath.Base(absolute))
	if err != nil || !samePublishedArchive(published.info, info) {
		return deliveryPublication{}
	}
	return deliveryPublication{path: absolute, name: name, createdAt: createdAt, archive: published}
}

// PreparedDelivery owns a verified, immutable snapshot of the ciphertext when
// it fits the file limit. A larger archive keeps only its verified metadata.
type PreparedDelivery struct {
	metadata   DeliveryMetadata
	ciphertext []byte
}

func (p PreparedDelivery) Metadata() DeliveryMetadata { return p.metadata }

func (PreparedDelivery) Format(s fmt.State, _ rune) {
	_, _ = io.WriteString(s, "[backup delivery redacted]")
}

// Archive returns a fresh reader over the verified bytes. It never reopens the
// original path. Metadata-only results do not have an archive reader.
func (p PreparedDelivery) Archive() (io.Reader, bool) {
	if p.ciphertext == nil {
		return nil, false
	}
	return deliveryReader{source: bytes.NewReader(p.ciphertext)}, true
}

type deliveryReader struct{ source *bytes.Reader }

func (r deliveryReader) Read(b []byte) (int, error) { return r.source.Read(b) }

func (deliveryReader) Format(s fmt.State, _ rune) {
	_, _ = io.WriteString(s, "[backup delivery reader redacted]")
}

// PrepareDelivery accepts only a receipt from a successful Create call. The
// exported local path, digest and manifest on Result are not the receipt.
// No key, plaintext, side effect on the source file, or transport is involved.
func (r Result) PrepareDelivery(ctx context.Context) (PreparedDelivery, error) {
	if err := ctx.Err(); err != nil {
		return PreparedDelivery{}, err
	}
	p := r.delivery
	if p.archive.info == nil || !generationPattern.MatchString(p.name) || p.createdAt.IsZero() {
		return PreparedDelivery{}, ErrDeliverySource
	}
	size := p.archive.info.Size()
	if size <= 0 || size > archiveMaxCiphertext {
		return PreparedDelivery{}, ErrDeliverySource
	}

	root, err := os.OpenRoot(filepath.Dir(p.path))
	if err != nil {
		return PreparedDelivery{}, ErrDeliveryVerify
	}
	defer root.Close()
	name := filepath.Base(p.path)
	before, err := root.Lstat(name)
	if err != nil || !samePublishedArchive(p.archive.info, before) {
		return PreparedDelivery{}, ErrDeliveryVerify
	}
	f, err := openDeliveryFile(root, name)
	if err != nil {
		return PreparedDelivery{}, ErrDeliveryVerify
	}
	defer f.Close()
	opened, err := f.Stat()
	if err != nil || !samePublishedArchive(p.archive.info, opened) {
		return PreparedDelivery{}, ErrDeliveryVerify
	}

	prepared := PreparedDelivery{metadata: DeliveryMetadata{
		Name: p.name, CreatedAt: p.createdAt.UTC(), Size: size, SHA256: p.archive.sha256,
		Mode: DeliveryMetadataOnly,
	}}
	h := sha256.New()
	var spool *bytes.Buffer
	var dst io.Writer = h
	if size <= DeliveryMaxBytes {
		spool = bytes.NewBuffer(make([]byte, 0, int(size)))
		dst = io.MultiWriter(h, spool)
	}
	input := &archiveContextReader{ctx: ctx, reader: f}
	n, readErr := io.Copy(dst, io.LimitReader(input, size))
	var trailing [1]byte
	extra, endErr := io.ReadFull(input, trailing[:])
	if err := ctx.Err(); err != nil {
		return PreparedDelivery{}, err
	}
	if readErr != nil || n != size || extra != 0 || endErr != io.EOF || hex.EncodeToString(h.Sum(nil)) != p.archive.sha256 {
		return PreparedDelivery{}, ErrDeliveryVerify
	}
	if spool != nil {
		prepared.ciphertext = spool.Bytes()
		prepared.metadata.Mode = DeliveryArchive
	}
	return prepared, nil
}

func samePublishedArchive(expected, current os.FileInfo) bool {
	return current.Mode().IsRegular() && current.Size() == expected.Size() && os.SameFile(expected, current)
}
