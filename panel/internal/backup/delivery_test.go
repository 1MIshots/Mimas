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
	"runtime"
	"strings"
	"testing"
	"time"
)

const privateBackupMarker = "private-server-path.age"

func testDeliveryPublication(t *testing.T, write func(io.Writer) error) Result {
	t.Helper()
	path := filepath.Join(t.TempDir(), privateBackupMarker)
	published, err := publish(t.Context(), path, write)
	if err != nil {
		t.Fatal(err)
	}
	now := time.Date(2026, 12, 18, 21, 0, 0, 0, time.FixedZone("local", 3*60*60))
	return Result{
		Path: path, SHA256: published.sha256, Manifest: Manifest{CreatedAt: now},
		delivery: bindDeliveryPublication(path, generationName(now), now, published),
	}
}

func testDeliveryBytes(t *testing.T, payload []byte) Result {
	t.Helper()
	return testDeliveryPublication(t, func(w io.Writer) error {
		_, err := w.Write(payload)
		return err
	})
}

func TestPrepareDeliveryRequiresACompletedPublication(t *testing.T) {
	published := testDeliveryBytes(t, []byte("synthetic ciphertext"))
	// Create may report these fields for the operator on an audit or durability
	// failure. They must not allow preparation of a delivery on their own.
	localOnly := Result{Path: published.Path, SHA256: published.SHA256, Manifest: published.Manifest}
	if prepared, err := localOnly.PrepareDelivery(t.Context()); !errors.Is(err, ErrDeliverySource) || prepared.Metadata() != (DeliveryMetadata{}) {
		t.Fatalf("a local-only result produced a delivery: %v", err)
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := published.PrepareDelivery(ctx); !errors.Is(err, context.Canceled) {
		t.Fatalf("cancelled preparation: %v", err)
	}
}

func TestPrepareDeliveryKeepsTheVerifiedBytesWhenTheFileChanges(t *testing.T) {
	payload := []byte("synthetic encrypted archive")
	r := testDeliveryBytes(t, payload)
	path := r.Path
	// Public fields remain convenient for the operator, but cannot change
	// which path the receipt reads or which metadata it exposes.
	r.Path, r.SHA256, r.Manifest.CreatedAt = "arbitrary-private-path", "not-a-digest", time.Time{}
	p, err := r.PrepareDelivery(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	m := p.Metadata()
	wantHash := sha256.Sum256(payload)
	if !generationPattern.MatchString(m.Name) || m.Name == filepath.Base(path) ||
		m.Mode != DeliveryArchive || m.Size != int64(len(payload)) ||
		m.SHA256 != hex.EncodeToString(wantHash[:]) || m.CreatedAt.Location() != time.UTC || m.CreatedAt.Hour() != 18 {
		t.Fatalf("incorrect neutral metadata: %+v", m)
	}

	if err := os.WriteFile(path, bytes.Repeat([]byte{'x'}, len(payload)), 0600); err != nil {
		t.Fatal(err)
	}
	for i := range 2 {
		body, ok := p.Archive()
		if !ok {
			t.Fatal("file-sized backup has no body")
		}
		data, err := io.ReadAll(body)
		if err != nil || !bytes.Equal(data, payload) {
			t.Fatalf("reader %d no longer matches the verified ciphertext", i)
		}
		if printable := fmt.Sprintf("%+v %#v", p, body); printable != "[backup delivery redacted] [backup delivery reader redacted]" {
			t.Fatal("prepared delivery exposes its storage when formatted")
		}
		if i == 0 {
			if err := os.Rename(path, path+".old"); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(path, []byte("replacement file"), 0600); err != nil {
				t.Fatal(err)
			}
		}
	}
}

func TestPrepareDeliveryRejectsChangesBeforeVerification(t *testing.T) {
	payload := []byte("ciphertext")
	for _, test := range []struct {
		name   string
		change func(*testing.T, string) error
	}{
		{"wrong size", func(_ *testing.T, path string) error { return os.WriteFile(path, []byte("smaller"), 0600) }},
		{"wrong hash at same size", func(_ *testing.T, path string) error {
			return os.WriteFile(path, bytes.Repeat([]byte{'x'}, len(payload)), 0600)
		}},
		{"missing file", func(_ *testing.T, path string) error { return os.Remove(path) }},
		{"new file with matching contents", func(_ *testing.T, path string) error {
			if err := os.Rename(path, path+".old"); err != nil {
				return err
			}
			return os.WriteFile(path, payload, 0600)
		}},
		{"symlink to the original file", func(t *testing.T, path string) error {
			if err := os.Rename(path, path+".old"); err != nil {
				return err
			}
			err := os.Symlink(path+".old", path)
			if err != nil && runtime.GOOS == "windows" {
				t.Skip("symlink creation may require a local Windows privilege")
			}
			return err
		}},
		{"directory", func(_ *testing.T, path string) error {
			if err := os.Rename(path, path+".old"); err != nil {
				return err
			}
			return os.Mkdir(path, 0700)
		}},
	} {
		t.Run(test.name, func(t *testing.T) {
			r := testDeliveryBytes(t, payload)
			if err := test.change(t, r.Path); err != nil {
				t.Fatal(err)
			}
			p, err := r.PrepareDelivery(t.Context())
			if !errors.Is(err, ErrDeliveryVerify) || p.Metadata() != (DeliveryMetadata{}) {
				t.Fatalf("changed file produced a delivery: %v", err)
			}
			if strings.Contains(err.Error(), privateBackupMarker) {
				t.Fatal("verification error discloses the local backup name")
			}
		})
	}
}

type deliveryZeros struct{}

func (deliveryZeros) Read(p []byte) (int, error) {
	clear(p)
	return len(p), nil
}

func TestPrepareDeliveryUsesTheDecimalLimitAndChecksWholeOversizedFiles(t *testing.T) {
	// Literal values keep this test independent of the production threshold.
	for _, size := range []int64{50_000_000, 50_000_001} {
		t.Run(fmt.Sprint(size), func(t *testing.T) {
			r := testDeliveryPublication(t, func(w io.Writer) error {
				_, err := io.CopyN(w, deliveryZeros{}, size)
				return err
			})
			p, err := r.PrepareDelivery(t.Context())
			if err != nil {
				t.Fatal(err)
			}
			h := sha256.New()
			if _, err := io.CopyN(h, deliveryZeros{}, size); err != nil {
				t.Fatal(err)
			}
			m := p.Metadata()
			if m.Size != size || m.SHA256 != hex.EncodeToString(h.Sum(nil)) {
				t.Fatalf("incorrect metadata: %+v", m)
			}
			body, ok := p.Archive()
			if size == 50_000_000 {
				if !ok || body == nil || m.Mode != DeliveryArchive {
					t.Fatal("limit is not inclusive")
				}
				h.Reset()
				n, err := io.Copy(h, body)
				if err != nil || n != size || hex.EncodeToString(h.Sum(nil)) != m.SHA256 {
					t.Fatal("the encrypted file reader did not return the verified bytes")
				}
				return
			}
			if ok || body != nil || m.Mode != DeliveryMetadataOnly || p.ciphertext != nil {
				t.Fatal("oversized backup should expose only metadata")
			}
			f, err := os.OpenFile(r.Path, os.O_WRONLY, 0)
			if err != nil {
				t.Fatal(err)
			}
			_, writeErr := f.WriteAt([]byte{1}, size-1)
			if err := errors.Join(writeErr, f.Close()); err != nil {
				t.Fatal(err)
			}
			if _, err := r.PrepareDelivery(t.Context()); !errors.Is(err, ErrDeliveryVerify) {
				t.Fatalf("the end of the oversized archive was not verified: %v", err)
			}
		})
	}
}
