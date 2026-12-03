package server

import (
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"runtime"
	"sync"
	"time"
)

// Certificate serves the certificate of the admin hostname from a pair of
// files (ADR-0026 п. 1). Every handshake checks whether either file changed
// (modification time, size or mode) and then reads the pair again, so a
// renewed certificate is used without a restart. A pair that fails the
// checks (unreadable, not a matching pair, not for the admin name, outside
// its validity period, a key that others can read) is not taken: the working certificate stays, the failure
// is logged once, and the pair is read again only after the files change
// again.
type Certificate struct {
	certFile, keyFile, hostname string
	logger                      *slog.Logger

	mu      sync.Mutex
	current *tls.Certificate
	seen    [2]stamp // the files as last read, taken or not
}

type stamp struct {
	modified time.Time
	size     int64
	mode     os.FileMode
}

// LoadCertificate reads the pair; it fails when the first reading fails.
func LoadCertificate(certFile, keyFile, hostname string, logger *slog.Logger) (*Certificate, error) {
	c := &Certificate{certFile: certFile, keyFile: keyFile, hostname: hostname, logger: logger}
	seen, err := c.stamps()
	if err != nil {
		return nil, err
	}
	cert, err := c.read()
	if err != nil {
		return nil, err
	}
	c.current, c.seen = cert, seen
	return c, nil
}

// GetCertificate is tls.Config.GetCertificate.
func (c *Certificate) GetCertificate(*tls.ClientHelloInfo) (*tls.Certificate, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	seen, err := c.stamps()
	if err != nil || seen == c.seen {
		// A file that cannot be examined now is a renewal in progress or a
		// mistake; the working certificate stays.
		return c.current, nil
	}
	c.seen = seen
	cert, err := c.read()
	if err != nil {
		c.logger.Warn("admin certificate not reloaded, the previous one stays", "error", err.Error())
		return c.current, nil
	}
	c.current = cert
	c.logger.Info("admin certificate reloaded", "not_after", cert.Leaf.NotAfter.UTC().Format(time.RFC3339))
	return c.current, nil
}

func (c *Certificate) stamps() ([2]stamp, error) {
	var s [2]stamp
	for i, path := range []string{c.certFile, c.keyFile} {
		info, err := os.Stat(path)
		if err != nil {
			return s, err
		}
		s[i] = stamp{info.ModTime(), info.Size(), info.Mode()}
	}
	return s, nil
}

func (c *Certificate) read() (*tls.Certificate, error) {
	info, err := os.Stat(c.keyFile)
	if err != nil {
		return nil, fmt.Errorf("admin TLS key: %w", err)
	}
	if !info.Mode().IsRegular() {
		return nil, errors.New("admin TLS key: not a regular file")
	}
	if runtime.GOOS != "windows" && info.Mode().Perm()&0o077 != 0 {
		return nil, errors.New("admin TLS key: must not be readable by group or others (chmod 600)")
	}
	cert, err := tls.LoadX509KeyPair(c.certFile, c.keyFile)
	if err != nil {
		return nil, fmt.Errorf("admin TLS certificate: %w", err)
	}
	if cert.Leaf == nil {
		if cert.Leaf, err = x509.ParseCertificate(cert.Certificate[0]); err != nil {
			return nil, fmt.Errorf("admin TLS certificate: %w", err)
		}
	}
	if err := cert.Leaf.VerifyHostname(c.hostname); err != nil {
		return nil, fmt.Errorf("admin TLS certificate: not for the admin hostname: %w", err)
	}
	// A browser refuses a certificate outside its validity period, so such a
	// pair must not replace the working one (issue #64).
	now := time.Now()
	if now.Before(cert.Leaf.NotBefore) {
		return nil, fmt.Errorf("admin TLS certificate: not yet valid: valid from %s", cert.Leaf.NotBefore.UTC().Format(time.RFC3339))
	}
	if now.After(cert.Leaf.NotAfter) {
		return nil, fmt.Errorf("admin TLS certificate: expired at %s", cert.Leaf.NotAfter.UTC().Format(time.RFC3339))
	}
	return &cert, nil
}

// AdminTLS is the TLS configuration of the admin listeners: HTTP/2 and
// HTTP/1.1 (browsers), TLS 1.2 or newer, the certificate from c.
func AdminTLS(c *Certificate) *tls.Config {
	return &tls.Config{
		NextProtos:     []string{"h2", "http/1.1"},
		MinVersion:     tls.VersionTLS12,
		GetCertificate: c.GetCertificate,
	}
}
