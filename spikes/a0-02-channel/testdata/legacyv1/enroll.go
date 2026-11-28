package channel

import (
	"crypto/rand"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/hex"
	"fmt"
	"sync"
	"time"
)

// Registry is the panel-side record of nodes, enrollment tokens and revocations.
type Registry struct {
	mu      sync.Mutex
	ca      *CA
	now     func() time.Time
	certTTL time.Duration
	nodes   map[string]*nodeRecord
	tokens  map[string]*tokenRecord // sha256(token) → record; the token itself is never stored
	revoked map[string]bool         // certificate serial (hex)
}

type nodeRecord struct {
	id         string
	certSerial string // current certificate, empty until enrolled
}

type tokenRecord struct {
	nodeID  string
	expires time.Time
	used    bool
}

// NewRegistry creates a registry.
func NewRegistry(ca *CA, now func() time.Time, certTTL time.Duration) *Registry {
	return &Registry{ca: ca, now: now, certTTL: certTTL, nodes: map[string]*nodeRecord{},
		tokens: map[string]*tokenRecord{}, revoked: map[string]bool{}}
}

func tokenKey(tok string) string {
	s := sha256.Sum256([]byte(tok))
	return hex.EncodeToString(s[:])
}

// CreateNode pre-creates a node record ("Добавить ноду").
func (r *Registry) CreateNode(id string) error {
	if !nodeIDRE.MatchString(id) {
		return fmt.Errorf("invalid node id %q", id)
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if _, ok := r.nodes[id]; ok {
		return fmt.Errorf("node %q already exists", id)
	}
	r.nodes[id] = &nodeRecord{id: id}
	return nil
}

// IssueToken returns a one-time enrollment token bound to the node.
func (r *Registry) IssueToken(nodeID string, ttl time.Duration) (string, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if _, ok := r.nodes[nodeID]; !ok {
		return "", fmt.Errorf("%w: %q", ErrUnknownNode, nodeID)
	}
	b := make([]byte, 32)
	if _, err := rand.Read(b); err != nil {
		return "", err
	}
	tok := base64.RawURLEncoding.EncodeToString(b)
	r.tokens[tokenKey(tok)] = &tokenRecord{nodeID: nodeID, expires: r.now().Add(ttl)}
	return tok, nil
}

// Enroll consumes a token and signs the node CSR. Re-enrollment of a node
// revokes its previous certificate (VPS replacement, §6.1).
func (r *Registry) Enroll(token string, csrDER []byte) (*x509.Certificate, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	t, ok := r.tokens[tokenKey(token)]
	if !ok || t.used || !r.now().Before(t.expires) {
		return nil, ErrTokenInvalid
	}
	node, ok := r.nodes[t.nodeID]
	if !ok {
		return nil, ErrTokenInvalid
	}
	cert, err := r.ca.SignNodeCSR(csrDER, node.id, r.now(), r.certTTL)
	if err != nil {
		return nil, err // token stays unused: a malformed CSR must not burn it
	}
	t.used = true
	if node.certSerial != "" {
		r.revoked[node.certSerial] = true
	}
	node.certSerial = cert.SerialNumber.Text(16)
	return cert, nil
}

// Revoke revokes the node's current certificate.
func (r *Registry) Revoke(nodeID string) error {
	r.mu.Lock()
	defer r.mu.Unlock()
	node, ok := r.nodes[nodeID]
	if !ok {
		return fmt.Errorf("%w: %q", ErrUnknownNode, nodeID)
	}
	if node.certSerial != "" {
		r.revoked[node.certSerial] = true
		node.certSerial = ""
	}
	return nil
}

// Authorize checks a verified client certificate and returns the node ID.
// Only the node's current, unrevoked certificate is accepted.
func (r *Registry) Authorize(c *x509.Certificate) (string, error) {
	id, err := NodeIDFromCert(c)
	if err != nil {
		return "", err
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	sn := c.SerialNumber.Text(16)
	node, ok := r.nodes[id]
	if !ok || r.revoked[sn] || node.certSerial != sn {
		return "", fmt.Errorf("%w: certificate for %q is not current or is revoked", ErrIdentity, id)
	}
	return id, nil
}
