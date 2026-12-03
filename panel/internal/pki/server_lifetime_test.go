package pki

import (
	"crypto/x509"
	"testing"
	"time"
)

func TestServerCertificateNeverOutlivesItsCA(t *testing.T) {
	now := time.Date(2030, 1, 1, 0, 0, 0, 0, time.UTC)
	ca, err := Generate(now.Add(-10*365*24*time.Hour + 36*time.Hour))
	if err != nil {
		t.Fatal(err)
	}
	pair, err := ca.ServerCertificate([]string{"panel.example"}, now)
	if err != nil {
		t.Fatal(err)
	}
	leaf, err := x509.ParseCertificate(pair.Certificate[0])
	if err != nil {
		t.Fatal(err)
	}
	if leaf.NotAfter.After(ca.Certificate().NotAfter) {
		t.Fatalf("server expires %s, after its CA %s", leaf.NotAfter, ca.Certificate().NotAfter)
	}
	if _, err := leaf.Verify(x509.VerifyOptions{Roots: ca.Pool(), DNSName: "panel.example", CurrentTime: now}); err != nil {
		t.Fatal(err)
	}
}

func TestServerCertificateRequiresACurrentlyValidCA(t *testing.T) {
	now := time.Date(2030, 1, 1, 0, 0, 0, 0, time.UTC)
	ca, err := Generate(now)
	if err != nil {
		t.Fatal(err)
	}
	for name, at := range map[string]time.Time{
		"not yet valid": ca.Certificate().NotBefore.Add(-time.Second),
		"expires now":   ca.Certificate().NotAfter,
		"expired":       ca.Certificate().NotAfter.Add(time.Second),
	} {
		t.Run(name, func(t *testing.T) {
			if _, err := ca.ServerCertificate([]string{"panel.example"}, at); err == nil {
				t.Fatal("issued a server certificate under an unusable CA")
			}
		})
	}
}
