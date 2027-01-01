package backup

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"time"

	"github.com/1mishots/mimas/panel/internal/audit"
	panelcrypto "github.com/1mishots/mimas/panel/internal/crypto"
	"github.com/jackc/pgx/v5/pgxpool"
)

type Options struct {
	Recipients                     []string
	KEKFile, CAKeyFile, CACertFile string
	Directory, Output, TempDir     string
	RetentionDays                  int
	PGDump, PanelVersion           string
}

type Result struct {
	Path     string
	SHA256   string
	Manifest Manifest
	Removed  int
	delivery deliveryPublication
}

func (Options) Format(s fmt.State, _ rune) { _, _ = io.WriteString(s, "[backup options redacted]") }

var ErrAudit = errors.New("backup was published, but its audit record or retention failed; retain the reported file and checksum")

// Create holds one exported DB snapshot only through pg_dump. The dump is
// staged under an ephemeral in-memory age identity, never as plaintext. It
// then publishes the final encrypted archive, records the event, and only
// after these succeed prunes recognized older generations.
func Create(ctx context.Context, pool *pgxpool.Pool, rawURL string, options Options) (Result, error) {
	if err := ValidateRecipients(options.Recipients); err != nil {
		return Result{}, err
	}
	if options.RetentionDays == 0 {
		options.RetentionDays = 7
	}
	if options.RetentionDays < 7 || options.RetentionDays > 3650 || (options.Output == "" && options.Directory == "") || (options.Output != "" && options.Directory != "") {
		return Result{}, ErrFile
	}
	name := generationName(time.Now())
	path := options.Output
	if path == "" {
		path = filepath.Join(options.Directory, name)
	}
	info, err := os.Lstat(filepath.Dir(path))
	if err != nil || !info.IsDir() || (runtime.GOOS != "windows" && info.Mode().Perm()&0077 != 0) {
		return Result{}, ErrFile
	}
	key, rawKey, err := panelcrypto.LoadKeyFileForBackup(options.KEKFile)
	if err != nil {
		return Result{}, err
	}
	defer clear(rawKey)
	var caKey, caCert []byte
	if options.CAKeyFile != "" || options.CACertFile != "" {
		caKey, err = readPartFile(options.CAKeyFile, true)
		if err != nil {
			return Result{}, err
		}
		defer clear(caKey)
		caCert, err = readPartFile(options.CACertFile, false)
		if err != nil {
			return Result{}, err
		}
		pair, err := tls.X509KeyPair(caCert, caKey)
		if err != nil || len(pair.Certificate) == 0 {
			return Result{}, ErrArchive
		}
		cert, err := x509.ParseCertificate(pair.Certificate[0])
		if err != nil || !cert.IsCA || !cert.BasicConstraintsValid {
			return Result{}, ErrArchive
		}
	}
	work, err := os.MkdirTemp(options.TempDir, "mimas-backup-work-*")
	if err != nil {
		return Result{}, ErrFile
	}
	defer os.RemoveAll(work)
	var dump Part
	var manifest Manifest
	err = WithSnapshot(ctx, pool, key, options.PanelVersion, func(id string, m Manifest) error {
		if len(m.Nodes) > 0 && len(caKey) == 0 {
			return errors.New("backup requires the configured panel CA while nodes exist")
		}
		manifest = m
		var err error
		dump, err = stageDump(ctx, options.PGDump, rawURL, id, work)
		return err
	})
	if err != nil {
		return Result{}, err
	}
	parts := []Part{dump, bytesPart(KEKPart, rawKey)}
	if caKey != nil {
		parts = append(parts, bytesPart(CAKeyPart, caKey), bytesPart(CACertPart, caCert))
	}
	published, err := publish(ctx, path, func(dst io.Writer) error {
		var err error
		manifest, err = Write(ctx, dst, options.Recipients, manifest, parts)
		return err
	})
	sum := published.sha256
	if err != nil {
		if sum != "" {
			return Result{Path: path, SHA256: sum, Manifest: manifest}, err
		}
		return Result{}, err
	}
	result := Result{Path: path, SHA256: sum, Manifest: manifest}
	err = audit.RecordAlone(ctx, pool, audit.Event{Action: "backup.created", TargetKind: "backup", TargetID: sum, Outcome: "succeeded", Details: map[string]any{"schema_version": manifest.SchemaVersion, "control_epoch": manifest.ControlEpoch, "parts": len(manifest.Parts)}})
	if err != nil {
		return result, ErrAudit
	}
	if options.Directory != "" {
		result.Removed, err = Prune(options.Directory, options.RetentionDays)
		if err != nil {
			return result, ErrAudit
		}
	}
	// Failure may return a local path and hash for the operator, but only a
	// completely successful Create can be prepared for delivery.
	result.delivery = bindDeliveryPublication(path, name, manifest.CreatedAt, published)
	return result, nil
}

func bytesPart(name string, data []byte) Part {
	return Part{Name: name, Size: int64(len(data)), Open: func() (io.ReadCloser, error) { return io.NopCloser(bytes.NewReader(data)), nil }}
}

// Fstat and read the SAME descriptor, including the CA pair used by the archive.
func readPartFile(path string, private bool) ([]byte, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, ErrArchive
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil || !info.Mode().IsRegular() || (private && runtime.GOOS != "windows" && info.Mode().Perm()&0077 != 0) {
		return nil, ErrArchive
	}
	data, err := io.ReadAll(io.LimitReader(f, archiveMaxSecret+1))
	if err != nil || len(data) == 0 || len(data) > archiveMaxSecret {
		clear(data)
		return nil, ErrArchive
	}
	return data, nil
}
