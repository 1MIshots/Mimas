package server

import (
	"bytes"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"io"
	"log/slog"
	"math/big"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"testing"
	"time"
)

// ADR-0026 (A2 step 10б): the admin listener serves the certificate of the
// admin hostname from files and picks up a renewed one without a restart; a
// broken renewal keeps the working certificate.

const adminName = "admin.mimas.test"

type lockedBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *lockedBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *lockedBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

// issue writes a self-signed certificate for names, valid from an hour ago
// for a day, and its key.
func issue(t *testing.T, certFile, keyFile string, serial int64, names ...string) {
	t.Helper()
	issueValid(t, certFile, keyFile, serial, time.Now().Add(-time.Hour), time.Now().Add(24*time.Hour), names...)
}

// issueValid is issue with the given validity period.
func issueValid(t *testing.T, certFile, keyFile string, serial int64, notBefore, notAfter time.Time, names ...string) {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	template := &x509.Certificate{SerialNumber: big.NewInt(serial), Subject: pkix.Name{CommonName: "mimas test"},
		NotBefore: notBefore, NotAfter: notAfter, DNSNames: names,
		KeyUsage: x509.KeyUsageDigitalSignature, ExtKeyUsage: []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth}}
	der, err := x509.CreateCertificate(rand.Reader, template, template, &key.PublicKey, key)
	if err != nil {
		t.Fatal(err)
	}
	keyDER, err := x509.MarshalPKCS8PrivateKey(key)
	if err != nil {
		t.Fatal(err)
	}
	writeFile(t, certFile, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der}), 0o644)
	writeFile(t, keyFile, pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: keyDER}), 0o600)
}

// writeFile replaces a file and moves its modification time on, so a reload
// sees the change even within the file system's time resolution.
func writeFile(t *testing.T, path string, data []byte, mode os.FileMode) {
	t.Helper()
	old, statErr := os.Stat(path)
	if err := os.WriteFile(path, data, mode); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(path, mode); err != nil {
		t.Fatal(err)
	}
	if statErr == nil {
		next := old.ModTime().Add(time.Second)
		if err := os.Chtimes(path, next, next); err != nil {
			t.Fatal(err)
		}
	}
}

func serialOf(t *testing.T, c *Certificate) int64 {
	t.Helper()
	cert, err := c.GetCertificate(&tls.ClientHelloInfo{ServerName: adminName})
	if err != nil {
		t.Fatal(err)
	}
	leaf, err := x509.ParseCertificate(cert.Certificate[0])
	if err != nil {
		t.Fatal(err)
	}
	return leaf.SerialNumber.Int64()
}

func files(t *testing.T) (certFile, keyFile string) {
	dir := t.TempDir()
	return filepath.Join(dir, "admin.crt"), filepath.Join(dir, "admin.key")
}

func TestCertificateServesTheFilesAndReloadsThem(t *testing.T) {
	certFile, keyFile := files(t)
	issue(t, certFile, keyFile, 1, adminName)
	logs := &lockedBuffer{}
	c, err := LoadCertificate(certFile, keyFile, adminName, slog.New(slog.NewTextHandler(logs, nil)))
	if err != nil {
		t.Fatal(err)
	}
	if got := serialOf(t, c); got != 1 {
		t.Fatalf("serial %d, want 1", got)
	}
	issue(t, certFile, keyFile, 2, adminName)
	if got := serialOf(t, c); got != 2 {
		t.Fatalf("after renewal: serial %d, want 2", got)
	}
	if !strings.Contains(logs.String(), "admin certificate reloaded") {
		t.Fatalf("no record of the reload: %s", logs.String())
	}
}

func TestABrokenRenewalKeepsTheWorkingCertificate(t *testing.T) {
	certFile, keyFile := files(t)
	issue(t, certFile, keyFile, 1, adminName)
	logs := &lockedBuffer{}
	c, err := LoadCertificate(certFile, keyFile, adminName, slog.New(slog.NewTextHandler(logs, nil)))
	if err != nil {
		t.Fatal(err)
	}
	otherCert, otherKey := files(t)
	issue(t, otherCert, otherKey, 7, adminName)
	other, err := os.ReadFile(otherCert)
	if err != nil {
		t.Fatal(err)
	}
	wrongName, wrongKey := files(t)
	issue(t, wrongName, wrongKey, 8, "other.mimas.test")
	wrong, err := os.ReadFile(wrongName)
	if err != nil {
		t.Fatal(err)
	}
	wrongKeyPEM, err := os.ReadFile(wrongKey)
	if err != nil {
		t.Fatal(err)
	}
	for name, change := range map[string]func(){
		"garbage":                       func() { writeFile(t, certFile, []byte("not a certificate"), 0o644) },
		"a certificate without its key": func() { writeFile(t, certFile, other, 0o644) },
		"another name": func() {
			writeFile(t, certFile, wrong, 0o644)
			writeFile(t, keyFile, wrongKeyPEM, 0o600)
		},
	} {
		change()
		for range 3 {
			if got := serialOf(t, c); got != 1 {
				t.Fatalf("%s: serial %d, want the working 1", name, got)
			}
		}
		issue(t, certFile, keyFile, 1, adminName)
		if got := serialOf(t, c); got != 1 {
			t.Fatalf("%s: back to a good pair: serial %d", name, got)
		}
	}
	if n := strings.Count(logs.String(), "admin certificate not reloaded"); n != 3 {
		t.Fatalf("%d records of a failed reload, want one per broken change: %s", n, logs.String())
	}
}

// Issue #64: a pair outside its validity period is not taken. A browser
// refuses it, so a renewal that is already expired or not yet valid must not
// push out the working certificate, and the panel must not start with one.
func TestCertificateMustBeValidNow(t *testing.T) {
	now := time.Now()
	periods := map[string][2]time.Time{
		"expired":       {now.Add(-48 * time.Hour), now.Add(-time.Minute)},
		"not yet valid": {now.Add(time.Minute), now.Add(48 * time.Hour)},
	}
	for name, period := range periods {
		certFile, keyFile := files(t)
		issueValid(t, certFile, keyFile, 1, period[0], period[1], adminName)
		if _, err := LoadCertificate(certFile, keyFile, adminName, slog.New(slog.NewTextHandler(io.Discard, nil))); err == nil {
			t.Errorf("%s: loaded at start", name)
		}
	}

	certFile, keyFile := files(t)
	issue(t, certFile, keyFile, 1, adminName)
	logs := &lockedBuffer{}
	c, err := LoadCertificate(certFile, keyFile, adminName, slog.New(slog.NewTextHandler(logs, nil)))
	if err != nil {
		t.Fatal(err)
	}
	serial := int64(10)
	for name, period := range periods {
		serial++
		issueValid(t, certFile, keyFile, serial, period[0], period[1], adminName)
		for range 3 {
			if got := serialOf(t, c); got != 1 {
				t.Fatalf("%s renewal: serial %d, want the working 1", name, got)
			}
		}
		if !strings.Contains(logs.String(), "admin certificate not reloaded") || !strings.Contains(logs.String(), name) {
			t.Fatalf("%s renewal: no reason in the log: %s", name, logs.String())
		}
	}
	// A good renewal afterwards is taken.
	issue(t, certFile, keyFile, 3, adminName)
	if got := serialOf(t, c); got != 3 {
		t.Fatalf("after a good renewal: serial %d, want 3", got)
	}
}

func TestCertificateRefusesAKeyOthersCanRead(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("file modes are POSIX")
	}
	certFile, keyFile := files(t)
	issue(t, certFile, keyFile, 1, adminName)
	if err := os.Chmod(keyFile, 0o640); err != nil {
		t.Fatal(err)
	}
	logger := slog.New(slog.NewTextHandler(&lockedBuffer{}, nil))
	if _, err := LoadCertificate(certFile, keyFile, adminName, logger); err == nil {
		t.Fatal("a group-readable key was accepted")
	}
	if err := os.Chmod(keyFile, 0o600); err != nil {
		t.Fatal(err)
	}
	c, err := LoadCertificate(certFile, keyFile, adminName, logger)
	if err != nil {
		t.Fatal(err)
	}
	// A renewal with a readable key is not taken.
	issue(t, certFile, keyFile, 2, adminName)
	if err := os.Chmod(keyFile, 0o604); err != nil {
		t.Fatal(err)
	}
	if got := serialOf(t, c); got != 1 {
		t.Fatalf("a renewal with a world-readable key was taken: serial %d", got)
	}
	// Fixing only the mode is a change too: the renewal is taken then.
	if err := os.Chmod(keyFile, 0o600); err != nil {
		t.Fatal(err)
	}
	if got := serialOf(t, c); got != 2 {
		t.Fatalf("after chmod 600: serial %d, want 2", got)
	}
}

func TestCertificateMustBeForTheAdminName(t *testing.T) {
	certFile, keyFile := files(t)
	issue(t, certFile, keyFile, 1, "other.mimas.test")
	logger := slog.New(slog.NewTextHandler(&lockedBuffer{}, nil))
	if _, err := LoadCertificate(certFile, keyFile, adminName, logger); err == nil {
		t.Fatal("a certificate for another name was accepted")
	}
	if _, err := LoadCertificate(certFile+".missing", keyFile, adminName, logger); err == nil {
		t.Fatal("a missing certificate file was accepted")
	}
}

// AdminTLS speaks HTTP/2 and HTTP/1.1 over TLS 1.2+ with the reloading
// certificate.
func TestAdminTLSUsesTheCertificate(t *testing.T) {
	certFile, keyFile := files(t)
	issue(t, certFile, keyFile, 5, adminName)
	c, err := LoadCertificate(certFile, keyFile, adminName, slog.New(slog.NewTextHandler(&lockedBuffer{}, nil)))
	if err != nil {
		t.Fatal(err)
	}
	config := AdminTLS(c)
	if config.MinVersion < tls.VersionTLS12 || len(config.Certificates) != 0 || config.GetCertificate == nil {
		t.Fatalf("tls config: %+v", config)
	}
	if strings.Join(config.NextProtos, ",") != "h2,http/1.1" {
		t.Fatalf("protocols %v", config.NextProtos)
	}
	cert, err := config.GetCertificate(&tls.ClientHelloInfo{ServerName: adminName})
	if err != nil || cert == nil {
		t.Fatalf("certificate %v %v", cert, err)
	}
}
