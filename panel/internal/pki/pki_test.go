package pki

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/hex"
	"net/url"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"
)

// ADR-0019: the panel CA, node certificates and identity.

const nodeID = "3f2b8c1e-5d4a-4b6f-9a0e-1c2d3e4f5a6b"

func newCA(t *testing.T) *CA {
	t.Helper()
	ca, err := Generate(time.Now())
	if err != nil {
		t.Fatal(err)
	}
	return ca
}

func csr(t *testing.T, mutate func(*x509.CertificateRequest)) ([]byte, *ecdsa.PrivateKey) {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	tpl := &x509.CertificateRequest{Subject: pkix.Name{CommonName: "node"}}
	if mutate != nil {
		mutate(tpl)
	}
	der, err := x509.CreateCertificateRequest(rand.Reader, tpl, key)
	if err != nil {
		t.Fatal(err)
	}
	return der, key
}

func TestCAFilesRoundTripAndTheKeyIsPrivate(t *testing.T) {
	ca := newCA(t)
	dir := t.TempDir()
	keyPath, certPath := filepath.Join(dir, "ca.key"), filepath.Join(dir, "ca.crt")
	if err := ca.WriteFiles(keyPath, certPath); err != nil {
		t.Fatal(err)
	}
	if runtime.GOOS != "windows" {
		if info, _ := os.Stat(keyPath); info.Mode().Perm() != 0o600 {
			t.Fatalf("CA key mode %v", info.Mode().Perm())
		}
	}
	loaded, err := Load(keyPath, certPath)
	if err != nil {
		t.Fatal(err)
	}
	if loaded.Fingerprint() != ca.Fingerprint() {
		t.Fatal("loaded CA differs")
	}
	if err := ca.WriteFiles(keyPath, certPath); err == nil {
		t.Fatal("an existing CA was overwritten")
	}
	key, _ := os.ReadFile(keyPath)
	if !strings.Contains(string(key), "PRIVATE KEY") {
		t.Fatal("key file is not a PEM private key")
	}
}

func TestLoadRefusesAKeyOthersCanRead(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("file modes are not enforced on Windows")
	}
	ca := newCA(t)
	dir := t.TempDir()
	keyPath, certPath := filepath.Join(dir, "ca.key"), filepath.Join(dir, "ca.crt")
	if err := ca.WriteFiles(keyPath, certPath); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(keyPath, 0o640); err != nil {
		t.Fatal(err)
	}
	if _, err := Load(keyPath, certPath); err == nil {
		t.Fatal("a CA key readable by the group was accepted")
	}
}

func TestLoadRefusesAKeyThatDoesNotMatchTheCertificate(t *testing.T) {
	a, b := newCA(t), newCA(t)
	dir := t.TempDir()
	if err := a.WriteFiles(filepath.Join(dir, "a.key"), filepath.Join(dir, "a.crt")); err != nil {
		t.Fatal(err)
	}
	if err := b.WriteFiles(filepath.Join(dir, "b.key"), filepath.Join(dir, "b.crt")); err != nil {
		t.Fatal(err)
	}
	if _, err := Load(filepath.Join(dir, "a.key"), filepath.Join(dir, "b.crt")); err == nil {
		t.Fatal("key of one CA loaded with the certificate of another")
	}
}

func TestFingerprintIsSHA256OfTheCACertificate(t *testing.T) {
	ca := newCA(t)
	sum := sha256.Sum256(ca.Certificate().Raw)
	if ca.Fingerprint() != hex.EncodeToString(sum[:]) {
		t.Fatal("fingerprint is not SHA-256 of the certificate")
	}
}

func TestNodeCertificateIdentityComesFromThePanelNotTheCSR(t *testing.T) {
	ca := newCA(t)
	der, key := csr(t, func(r *x509.CertificateRequest) {
		u, _ := url.Parse("mimas://node/00000000-0000-0000-0000-000000000000")
		r.URIs = []*url.URL{u}
		r.Subject.CommonName = "admin"
	})
	cert, err := ca.SignNodeCSR(der, nodeID, time.Now(), 90*24*time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	got, err := NodeIDFromCert(cert)
	if err != nil || got != nodeID {
		t.Fatalf("identity %q %v", got, err)
	}
	if !cert.PublicKey.(*ecdsa.PublicKey).Equal(&key.PublicKey) {
		t.Fatal("certificate key is not the node's own key")
	}
	if len(cert.ExtKeyUsage) != 1 || cert.ExtKeyUsage[0] != x509.ExtKeyUsageClientAuth || cert.IsCA {
		t.Fatalf("node certificate usage: %v CA=%v", cert.ExtKeyUsage, cert.IsCA)
	}
	if d := time.Until(cert.NotAfter); d < 89*24*time.Hour || d > 91*24*time.Hour {
		t.Fatalf("lifetime %v", d)
	}
	if _, err := cert.Verify(x509.VerifyOptions{Roots: ca.Pool(), KeyUsages: []x509.ExtKeyUsage{x509.ExtKeyUsageClientAuth}}); err != nil {
		t.Fatalf("node certificate does not chain to the CA: %v", err)
	}
}

func TestSignNodeCSRRefusesBadInput(t *testing.T) {
	ca := newCA(t)
	good, _ := csr(t, nil)
	broken := append([]byte(nil), good...)
	broken[len(broken)-3] ^= 0xff // breaks the signature
	rsaKey, _ := rsa.GenerateKey(rand.Reader, 2048)
	rsaCSR, _ := x509.CreateCertificateRequest(rand.Reader, &x509.CertificateRequest{}, rsaKey)
	for name, c := range map[string]struct {
		der []byte
		id  string
	}{
		"garbage": {[]byte("not a csr"), nodeID}, "bad signature": {broken, nodeID}, "RSA key": {rsaCSR, nodeID},
		"bad node id": {good, "node-1"}, "empty node id": {good, ""},
	} {
		if _, err := ca.SignNodeCSR(c.der, c.id, time.Now(), time.Hour); err == nil {
			t.Fatalf("%s accepted", name)
		}
	}
}

func TestNodeIDFromCertNeedsExactlyOneNodeURI(t *testing.T) {
	ca := newCA(t)
	der, _ := csr(t, nil)
	cert, _ := ca.SignNodeCSR(der, nodeID, time.Now(), time.Hour)
	for name, uris := range map[string][]string{
		"none": nil, "two": {"mimas://node/" + nodeID, "mimas://node/" + nodeID},
		"other scheme": {"https://node/" + nodeID}, "not a uuid": {"mimas://node/node-1"},
		"path after id": {"mimas://node/" + nodeID + "/x"},
	} {
		c := *cert
		c.URIs = nil
		for _, s := range uris {
			u, _ := url.Parse(s)
			c.URIs = append(c.URIs, u)
		}
		if _, err := NodeIDFromCert(&c); err == nil {
			t.Fatalf("%s: identity accepted", name)
		}
	}
	if _, err := NodeIDFromCert(nil); err == nil {
		t.Fatal("nil certificate accepted")
	}
}

func TestServerCertificateChainsToTheCAForItsNames(t *testing.T) {
	ca := newCA(t)
	pair, err := ca.ServerCertificate([]string{"panel.example", "127.0.0.1"}, time.Now())
	if err != nil {
		t.Fatal(err)
	}
	leaf, err := x509.ParseCertificate(pair.Certificate[0])
	if err != nil {
		t.Fatal(err)
	}
	if len(pair.Certificate) != 2 || string(pair.Certificate[1]) != string(ca.Certificate().Raw) {
		t.Fatal("server chain does not carry the CA for pinning")
	}
	for _, name := range []string{"panel.example", "127.0.0.1"} {
		if _, err := leaf.Verify(x509.VerifyOptions{Roots: ca.Pool(), DNSName: name, KeyUsages: []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth}}); err != nil {
			t.Fatalf("server certificate for %s: %v", name, err)
		}
	}
	if _, err := leaf.Verify(x509.VerifyOptions{Roots: ca.Pool(), DNSName: "other.example"}); err == nil {
		t.Fatal("server certificate valid for a name it was not issued for")
	}
	if _, err := ca.ServerCertificate(nil, time.Now()); err == nil {
		t.Fatal("server certificate without names")
	}
}
