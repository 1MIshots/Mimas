package control

import (
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"log/slog"
	"sync"
	"time"
)

const (
	serverCertificateRenewBefore = 7 * 24 * time.Hour
	serverCertificateRetry       = time.Minute
)

// serverCertificates publishes immutable certificates to TLS handshakes.
// A mutex bounds concurrent renewal to one issuer; old certificates remain
// untouched for handshakes that already hold them. No key is written to disk.
type serverCertificates struct {
	mu      sync.Mutex
	ca      *x509.Certificate
	now     func() time.Time
	issue   func(time.Time) (tls.Certificate, error)
	logger  *slog.Logger
	current *tls.Certificate
	renewAt time.Time
	retryAt time.Time
}

func newServerCertificates(ca *x509.Certificate, now func() time.Time, issue func(time.Time) (tls.Certificate, error), logger *slog.Logger) (*serverCertificates, error) {
	c := &serverCertificates{ca: ca, now: now, issue: issue, logger: logger}
	if err := c.replace(now()); err != nil {
		return nil, fmt.Errorf("issue control endpoint certificate: %w", err)
	}
	return c, nil
}

// replace is called at construction or with mu held. A failed issuance
// never changes the current certificate or its renewal deadline.
func (c *serverCertificates) replace(now time.Time) error {
	pair, err := c.issue(now)
	if err != nil {
		return err
	}
	if len(pair.Certificate) == 0 {
		return errors.New("issuer returned no server certificate")
	}
	leaf, err := x509.ParseCertificate(pair.Certificate[0])
	if err != nil {
		return err
	}
	pair.Leaf = leaf
	c.current = &pair
	c.renewAt = leaf.NotAfter.Add(-serverCertificateRenewBefore)
	// A leaf capped by CA expiry cannot be extended by this CA. Avoid
	// regenerating a key on every connection in its last week. Rotation of
	// the CA itself remains a separate operation (the rest of R17).
	if !leaf.NotAfter.Before(c.ca.NotAfter) {
		c.renewAt = leaf.NotAfter
	}
	c.retryAt = time.Time{}
	return nil
}

func (c *serverCertificates) get(_ *tls.ClientHelloInfo) (*tls.Certificate, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	now := c.now()
	if now.Before(c.ca.NotBefore) || !now.Before(c.ca.NotAfter) {
		return nil, errors.New("control CA is not currently valid; CA rotation is required")
	}
	usable := !now.Before(c.current.Leaf.NotBefore) && now.Before(c.current.Leaf.NotAfter)
	if usable && (now.Before(c.renewAt) || now.Before(c.retryAt)) {
		return c.current, nil
	}
	if err := c.replace(now); err != nil {
		// Only a still-valid certificate can bridge a transient failure.
		// Retry at most once a minute while it lasts; after expiry no
		// caller receives the old certificate, even during the retry delay.
		// Issuance may have waited, so the pre-issuance clock is stale.
		now = c.now()
		usable = !now.Before(c.current.Leaf.NotBefore) && now.Before(c.current.Leaf.NotAfter) &&
			!now.Before(c.ca.NotBefore) && now.Before(c.ca.NotAfter)
		c.retryAt = now.Add(serverCertificateRetry)
		c.logger.Warn("control endpoint certificate renewal failed", "retaining_valid_certificate", usable,
			"not_after", c.current.Leaf.NotAfter.UTC())
		if usable {
			return c.current, nil
		}
		return nil, errors.New("cannot renew control endpoint certificate")
	}
	c.logger.Info("control endpoint certificate renewed", "not_after", c.current.Leaf.NotAfter.UTC())
	return c.current, nil
}
