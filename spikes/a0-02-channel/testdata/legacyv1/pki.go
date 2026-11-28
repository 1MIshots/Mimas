package channel

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/hex"
	"errors"
	"fmt"
	"math/big"
	"net/url"
	"regexp"
	"strings"
	"time"
)

// NodeURIPrefix is the URI SAN scheme that carries node identity in a client
// certificate. Identity is never taken from headers or message fields.
const NodeURIPrefix = "mimas://node/"

var nodeIDRE = regexp.MustCompile(`^[a-z0-9][a-z0-9-]{0,62}$`)

// CA is the panel's control-plane certificate authority.
type CA struct {
	Cert *x509.Certificate
	key  *ecdsa.PrivateKey
}

func serial() (*big.Int, error) {
	return rand.Int(rand.Reader, new(big.Int).Lsh(big.NewInt(1), 127))
}

// NewCA creates a self-signed ECDSA P-256 CA.
func NewCA(name string, now time.Time) (*CA, error) {
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return nil, err
	}
	sn, err := serial()
	if err != nil {
		return nil, err
	}
	tpl := &x509.Certificate{
		SerialNumber:          sn,
		Subject:               pkix.Name{CommonName: name},
		NotBefore:             now.Add(-24 * time.Hour),
		NotAfter:              now.Add(10 * 365 * 24 * time.Hour),
		IsCA:                  true,
		BasicConstraintsValid: true,
		MaxPathLenZero:        true,
		KeyUsage:              x509.KeyUsageCertSign | x509.KeyUsageCRLSign,
	}
	der, err := x509.CreateCertificate(rand.Reader, tpl, tpl, &key.PublicKey, key)
	if err != nil {
		return nil, err
	}
	cert, err := x509.ParseCertificate(der)
	if err != nil {
		return nil, err
	}
	return &CA{Cert: cert, key: key}, nil
}

func fingerprint(der []byte) string {
	s := sha256.Sum256(der)
	return hex.EncodeToString(s[:])
}

// Fingerprint is the hex SHA-256 of the CA certificate (pinned by installers).
func (ca *CA) Fingerprint() string { return fingerprint(ca.Cert.Raw) }

// Pool returns a pool containing only this CA.
func (ca *CA) Pool() *x509.CertPool {
	p := x509.NewCertPool()
	p.AddCert(ca.Cert)
	return p
}

// IssueServer issues the panel's control endpoint certificate. The chain
// includes the CA so a node can check its pinned fingerprint.
func (ca *CA) IssueServer(dnsNames []string, now time.Time) (tls.Certificate, error) {
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return tls.Certificate{}, err
	}
	sn, err := serial()
	if err != nil {
		return tls.Certificate{}, err
	}
	tpl := &x509.Certificate{
		SerialNumber: sn,
		Subject:      pkix.Name{CommonName: dnsNames[0]},
		DNSNames:     dnsNames,
		NotBefore:    now.Add(-24 * time.Hour),
		NotAfter:     now.Add(365 * 24 * time.Hour),
		KeyUsage:     x509.KeyUsageDigitalSignature,
		ExtKeyUsage:  []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
	}
	der, err := x509.CreateCertificate(rand.Reader, tpl, ca.Cert, &key.PublicKey, ca.key)
	if err != nil {
		return tls.Certificate{}, err
	}
	return tls.Certificate{Certificate: [][]byte{der, ca.Cert.Raw}, PrivateKey: key}, nil
}

// SignNodeCSR signs a node CSR. Identity comes from the enrollment record, not
// from the CSR subject; the key comes from the CSR so it never leaves the node.
func (ca *CA) SignNodeCSR(csrDER []byte, nodeID string, now time.Time, ttl time.Duration) (*x509.Certificate, error) {
	if !nodeIDRE.MatchString(nodeID) {
		return nil, fmt.Errorf("invalid node id %q", nodeID)
	}
	csr, err := x509.ParseCertificateRequest(csrDER)
	if err != nil {
		return nil, fmt.Errorf("parse CSR: %w", err)
	}
	if err := csr.CheckSignature(); err != nil {
		return nil, fmt.Errorf("CSR signature: %w", err)
	}
	if _, ok := csr.PublicKey.(*ecdsa.PublicKey); !ok {
		return nil, errors.New("CSR key must be ECDSA")
	}
	sn, err := serial()
	if err != nil {
		return nil, err
	}
	u, _ := url.Parse(NodeURIPrefix + nodeID)
	tpl := &x509.Certificate{
		SerialNumber: sn,
		Subject:      pkix.Name{CommonName: "mimas-node " + nodeID},
		URIs:         []*url.URL{u},
		NotBefore:    now.Add(-5 * time.Minute),
		NotAfter:     now.Add(ttl),
		KeyUsage:     x509.KeyUsageDigitalSignature,
		ExtKeyUsage:  []x509.ExtKeyUsage{x509.ExtKeyUsageClientAuth},
	}
	der, err := x509.CreateCertificate(rand.Reader, tpl, ca.Cert, csr.PublicKey, ca.key)
	if err != nil {
		return nil, err
	}
	return x509.ParseCertificate(der)
}

// NodeIDFromCert extracts the node identity from a verified client certificate.
func NodeIDFromCert(c *x509.Certificate) (string, error) {
	if c == nil || len(c.URIs) != 1 {
		return "", fmt.Errorf("%w: certificate must carry exactly one node URI", ErrIdentity)
	}
	s := c.URIs[0].String()
	if !strings.HasPrefix(s, NodeURIPrefix) {
		return "", fmt.Errorf("%w: not a node certificate", ErrIdentity)
	}
	id := strings.TrimPrefix(s, NodeURIPrefix)
	if !nodeIDRE.MatchString(id) {
		return "", fmt.Errorf("%w: malformed node id", ErrIdentity)
	}
	return id, nil
}

// NewNodeKey creates a node key pair and a CSR for it.
func NewNodeKey() (*ecdsa.PrivateKey, []byte, error) {
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return nil, nil, err
	}
	csr, err := x509.CreateCertificateRequest(rand.Reader, &x509.CertificateRequest{
		Subject: pkix.Name{CommonName: "mimas-node"}}, key)
	return key, csr, err
}

// PinnedVerifier returns a tls.Config.VerifyPeerCertificate func that accepts a
// server only if its chain ends in a CA with the pinned fingerprint. Use with
// InsecureSkipVerify=true: this function replaces, not weakens, verification.
func PinnedVerifier(pin string, serverName string) func([][]byte, [][]*x509.Certificate) error {
	return func(raw [][]byte, _ [][]*x509.Certificate) error {
		if len(raw) < 2 {
			return errors.New("pinned verify: server did not present its CA")
		}
		pool := x509.NewCertPool()
		found := false
		for _, der := range raw[1:] {
			if fingerprint(der) != pin {
				continue
			}
			c, err := x509.ParseCertificate(der)
			if err != nil || !c.IsCA {
				return errors.New("pinned verify: pinned certificate is not a CA")
			}
			pool.AddCert(c)
			found = true
		}
		if !found {
			return errors.New("pinned verify: no certificate matches the pinned CA fingerprint")
		}
		leaf, err := x509.ParseCertificate(raw[0])
		if err != nil {
			return err
		}
		_, err = leaf.Verify(x509.VerifyOptions{Roots: pool, DNSName: serverName,
			KeyUsages: []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth}})
		return err
	}
}
