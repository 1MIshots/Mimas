package channel

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/x509"
	"crypto/x509/pkix"
	"errors"
	"net/url"
	"testing"
	"time"
)

type testPanelPKI struct {
	ca  *CA
	reg *Registry
	now time.Time
}

func newPKI(t *testing.T) *testPanelPKI {
	t.Helper()
	ca, err := NewCA("Mimas test control CA", t0)
	if err != nil {
		t.Fatal(err)
	}
	p := &testPanelPKI{ca: ca, now: t0}
	p.reg = NewRegistry(ca, func() time.Time { return p.now }, 30*24*time.Hour)
	return p
}

func enrollNode(t *testing.T, p *testPanelPKI, id string) *x509.Certificate {
	t.Helper()
	if err := p.reg.CreateNode(id); err != nil {
		t.Fatal(err)
	}
	tok, err := p.reg.IssueToken(id, 15*time.Minute)
	if err != nil {
		t.Fatal(err)
	}
	_, csr, err := NewNodeKey()
	if err != nil {
		t.Fatal(err)
	}
	cert, err := p.reg.Enroll(tok, csr)
	if err != nil {
		t.Fatalf("enroll: %v", err)
	}
	return cert
}

func TestEnrollIssuesClientCertWithNodeIdentity(t *testing.T) {
	p := newPKI(t)
	cert := enrollNode(t, p, "node-a")
	if _, err := cert.Verify(x509.VerifyOptions{Roots: p.ca.Pool(), CurrentTime: t0,
		KeyUsages: []x509.ExtKeyUsage{x509.ExtKeyUsageClientAuth}}); err != nil {
		t.Fatalf("issued cert does not verify for client auth: %v", err)
	}
	if id, err := NodeIDFromCert(cert); err != nil || id != "node-a" {
		t.Fatalf("identity: %q %v", id, err)
	}
	if id, err := p.reg.Authorize(cert); err != nil || id != "node-a" {
		t.Fatalf("authorize: %q %v", id, err)
	}
}

func TestTokenIsSingleUse(t *testing.T) {
	p := newPKI(t)
	p.reg.CreateNode("node-a")
	tok, _ := p.reg.IssueToken("node-a", 15*time.Minute)
	_, csr, _ := NewNodeKey()
	if _, err := p.reg.Enroll(tok, csr); err != nil {
		t.Fatal(err)
	}
	_, csr2, _ := NewNodeKey()
	if _, err := p.reg.Enroll(tok, csr2); !errors.Is(err, ErrTokenInvalid) {
		t.Fatalf("reused token: want ErrTokenInvalid, got %v", err)
	}
}

func TestTokenExpires(t *testing.T) {
	p := newPKI(t)
	p.reg.CreateNode("node-a")
	tok, _ := p.reg.IssueToken("node-a", 15*time.Minute)
	p.now = t0.Add(16 * time.Minute)
	_, csr, _ := NewNodeKey()
	if _, err := p.reg.Enroll(tok, csr); !errors.Is(err, ErrTokenInvalid) {
		t.Fatalf("expired token: want ErrTokenInvalid, got %v", err)
	}
}

func TestUnknownTokenRejected(t *testing.T) {
	p := newPKI(t)
	_, csr, _ := NewNodeKey()
	if _, err := p.reg.Enroll("made-up-token", csr); !errors.Is(err, ErrTokenInvalid) {
		t.Fatalf("want ErrTokenInvalid, got %v", err)
	}
}

func TestTokenOnlyForExistingNode(t *testing.T) {
	p := newPKI(t)
	if _, err := p.reg.IssueToken("ghost", time.Minute); !errors.Is(err, ErrUnknownNode) {
		t.Fatalf("want ErrUnknownNode, got %v", err)
	}
}

func TestCSRSubjectCannotChooseIdentity(t *testing.T) {
	p := newPKI(t)
	p.reg.CreateNode("node-a")
	tok, _ := p.reg.IssueToken("node-a", time.Minute)
	csr := csrWithURI(t, NodeURIPrefix+"node-admin")
	cert, err := p.reg.Enroll(tok, csr)
	if err != nil {
		t.Fatal(err)
	}
	if id, _ := NodeIDFromCert(cert); id != "node-a" || len(cert.URIs) != 1 {
		t.Fatalf("CSR influenced identity: %v", cert.URIs)
	}
}

func TestReEnrollRevokesOldCert(t *testing.T) {
	p := newPKI(t)
	old := enrollNode(t, p, "node-a")
	tok, _ := p.reg.IssueToken("node-a", time.Minute)
	_, csr, _ := NewNodeKey()
	fresh, err := p.reg.Enroll(tok, csr)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := p.reg.Authorize(old); !errors.Is(err, ErrIdentity) {
		t.Fatalf("old cert after re-enroll: want ErrIdentity, got %v", err)
	}
	if _, err := p.reg.Authorize(fresh); err != nil {
		t.Fatalf("new cert: %v", err)
	}
}

func TestRevokedCertNotAuthorized(t *testing.T) {
	p := newPKI(t)
	cert := enrollNode(t, p, "node-a")
	if err := p.reg.Revoke("node-a"); err != nil {
		t.Fatal(err)
	}
	if _, err := p.reg.Authorize(cert); !errors.Is(err, ErrIdentity) {
		t.Fatalf("want ErrIdentity, got %v", err)
	}
}

func TestPinnedVerifierRejectsOtherCA(t *testing.T) {
	p := newPKI(t)
	evil, _ := NewCA("evil", t0)
	srv, err := evil.IssueServer([]string{"panel.test"}, t0)
	if err != nil {
		t.Fatal(err)
	}
	chain := srv.Certificate
	if err := PinnedVerifier(p.ca.Fingerprint(), "panel.test")(chain, nil); err == nil {
		t.Fatal("server from a foreign CA accepted")
	}
	good, _ := p.ca.IssueServer([]string{"panel.test"}, t0)
	if err := PinnedVerifier(p.ca.Fingerprint(), "panel.test")(good.Certificate, nil); err != nil {
		t.Fatalf("legitimate panel rejected: %v", err)
	}
	if err := PinnedVerifier(p.ca.Fingerprint(), "other.test")(good.Certificate, nil); err == nil {
		t.Fatal("wrong server name accepted")
	}
}

func csrWithURI(t *testing.T, uri string) []byte {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	u, _ := url.Parse(uri)
	der, err := x509.CreateCertificateRequest(rand.Reader, &x509.CertificateRequest{
		Subject: pkix.Name{CommonName: "node-admin"}, URIs: []*url.URL{u}}, key)
	if err != nil {
		t.Fatal(err)
	}
	return der
}
