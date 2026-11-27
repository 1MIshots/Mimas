package channel

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math/rand"
	"net"
	"net/http"
	"time"
)

// Client-side errors.
var (
	ErrStreamUnsupported = errors.New("stream transport unavailable")
	ErrFenced            = errors.New("panel epoch is older than the node's: refusing a stale panel")
	ErrUnauthorized      = errors.New("control endpoint refused node identity")
	errAckDropped        = errors.New("test: ack dropped")
)

// EnrollNode enrolls with a one-time token, trusting only the pinned panel CA.
// It returns the node's client certificate and the CA pool for later sessions.
func EnrollNode(ctx context.Context, baseURL, serverName, token, caPin string) (tls.Certificate, *x509.CertPool, error) {
	return EnrollNodeWithDialer(ctx, baseURL, serverName, token, caPin, nil)
}

// EnrollNodeWithDialer permits an explicit source interface for diagnostics.
// The pinned CA and certificate verification are identical to EnrollNode.
func EnrollNodeWithDialer(ctx context.Context, baseURL, serverName, token, caPin string, dialer *net.Dialer) (tls.Certificate, *x509.CertPool, error) {
	key, csr, err := NewNodeKey()
	if err != nil {
		return tls.Certificate{}, nil, err
	}
	transport := &http.Transport{
		ForceAttemptHTTP2: true,
		TLSClientConfig: &tls.Config{
			MinVersion:            tls.VersionTLS13,
			ServerName:            serverName,
			InsecureSkipVerify:    true, // replaced by the pinned verifier below, not disabled
			VerifyPeerCertificate: PinnedVerifier(caPin, serverName),
		},
	}
	if dialer != nil {
		transport.DialContext = dialer.DialContext
	}
	defer transport.CloseIdleConnections()
	hc := &http.Client{Timeout: 30 * time.Second, Transport: transport}
	body, _ := json.Marshal(enrollRequest{Token: token, CSR: csr})
	req, _ := http.NewRequestWithContext(ctx, http.MethodPost, baseURL+"/v1/enroll", bytes.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	resp, err := hc.Do(req)
	if err != nil {
		return tls.Certificate{}, nil, fmt.Errorf("enroll: %w", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return tls.Certificate{}, nil, fmt.Errorf("enroll: status %d", resp.StatusCode)
	}
	var er enrollResponse
	if err := json.NewDecoder(io.LimitReader(resp.Body, 64<<10)).Decode(&er); err != nil {
		return tls.Certificate{}, nil, err
	}
	if fingerprint(er.CA) != caPin {
		return tls.Certificate{}, nil, errors.New("enroll: returned CA does not match the pin")
	}
	caCert, err := x509.ParseCertificate(er.CA)
	if err != nil {
		return tls.Certificate{}, nil, err
	}
	leaf, err := x509.ParseCertificate(er.Cert)
	if err != nil {
		return tls.Certificate{}, nil, err
	}
	pool := x509.NewCertPool()
	pool.AddCert(caCert)
	if _, err := leaf.Verify(x509.VerifyOptions{Roots: pool, KeyUsages: []x509.ExtKeyUsage{x509.ExtKeyUsageClientAuth}}); err != nil {
		return tls.Certificate{}, nil, fmt.Errorf("enroll: issued certificate does not verify: %w", err)
	}
	return tls.Certificate{Certificate: [][]byte{er.Cert}, PrivateKey: key, Leaf: leaf}, pool, nil
}

// ControlHTTPClient builds the mTLS HTTP/2 client used after enrollment.
func ControlHTTPClient(cert tls.Certificate, roots *x509.CertPool, serverName string) *http.Client {
	return &http.Client{Transport: &http.Transport{
		ForceAttemptHTTP2: true,
		TLSClientConfig: &tls.Config{
			MinVersion:   tls.VersionTLS13,
			ServerName:   serverName,
			RootCAs:      roots,
			Certificates: []tls.Certificate{cert},
		},
	}}
}

// NodeClient drives an Agent over the control channel.
type NodeClient struct {
	BaseURL string
	HTTP    *http.Client
	Agent   *Agent
	NodeID  string
	Now     func() time.Time
	// DropAck, when set and returning true, discards that ack and ends the
	// session — a test hook that simulates a lost acknowledgement.
	DropAck func(Ack) bool
}

func (c *NodeClient) now() time.Time {
	if c.Now != nil {
		return c.Now()
	}
	return time.Now()
}

func (c *NodeClient) hello() Envelope {
	st := c.Agent.State()
	return Envelope{
		ProtocolVersion: ProtocolVersion, ControlEpoch: st.Epoch, NodeID: c.NodeID,
		MessageID: randomID("hello-"), IssuedAt: c.now().UTC(), Type: TypeHello,
		Hello: &Hello{Capabilities: []string{"access_delta.v1", "transport.poll", "transport.stream"},
			LastSeq: st.LastSeq, ConfigRevision: st.ConfigRevision, AccessStateVersion: st.AccessStateVersion},
	}
}

func statusErr(code int) error {
	switch code {
	case http.StatusOK:
		return nil
	case http.StatusUnauthorized, http.StatusForbidden:
		return ErrUnauthorized
	case http.StatusConflict:
		return ErrFenced
	case http.StatusNotFound, http.StatusHTTPVersionNotSupported:
		return ErrStreamUnsupported
	}
	return fmt.Errorf("control endpoint: status %d", code)
}

// Stream runs one streaming session until it ends.
func (c *NodeClient) Stream(ctx context.Context) error {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	pr, pw := io.Pipe()
	out := make(chan Envelope, 16)
	go func() {
		enc := json.NewEncoder(pw)
		for {
			select {
			case env := <-out:
				if err := enc.Encode(env); err != nil {
					pw.CloseWithError(err)
					return
				}
			case <-ctx.Done():
				pw.CloseWithError(ctx.Err())
				return
			}
		}
	}()
	out <- c.hello()

	req, _ := http.NewRequestWithContext(ctx, http.MethodPost, c.BaseURL+"/v1/stream", pr)
	req.Header.Set("Content-Type", "application/x-ndjson")
	resp, err := c.HTTP.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.ProtoMajor != 2 && resp.StatusCode == http.StatusOK {
		return ErrStreamUnsupported
	}
	if err := statusErr(resp.StatusCode); err != nil {
		return err
	}
	dec := json.NewDecoder(resp.Body)
	for {
		var env Envelope
		if err := dec.Decode(&env); err != nil {
			return err
		}
		reply, err := c.Agent.Handle(env)
		if err != nil {
			return err
		}
		if reply == nil {
			continue
		}
		if c.DropAck != nil && c.DropAck(*reply.Ack) {
			return errAckDropped
		}
		select {
		case out <- *reply:
		case <-ctx.Done():
			return ctx.Err()
		}
	}
}

// PollOnce sends hello plus pending acks and processes returned commands. It
// returns the acks to send with the next poll.
func (c *NodeClient) PollOnce(ctx context.Context, acks []Envelope) ([]Envelope, error) {
	body, _ := json.Marshal(pollRequest{Hello: c.hello(), Acks: acks})
	req, _ := http.NewRequestWithContext(ctx, http.MethodPost, c.BaseURL+"/v1/poll", bytes.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	resp, err := c.HTTP.Do(req)
	if err != nil {
		return acks, err
	}
	defer resp.Body.Close()
	if err := statusErr(resp.StatusCode); err != nil {
		return acks, err
	}
	var pr pollResponse
	if err := json.NewDecoder(io.LimitReader(resp.Body, 4<<20)).Decode(&pr); err != nil {
		return acks, err
	}
	var next []Envelope
	for _, env := range pr.Commands {
		reply, err := c.Agent.Handle(env)
		if err != nil {
			return next, err
		}
		if reply != nil && (c.DropAck == nil || !c.DropAck(*reply.Ack)) {
			next = append(next, *reply)
		}
	}
	return next, nil
}

// RunConfig tunes reconnection.
type RunConfig struct {
	BackoffBase  time.Duration
	BackoffMax   time.Duration
	PollInterval time.Duration
	Rand         *rand.Rand
}

// Run keeps the node connected: stream first, polling when streaming is
// unavailable, exponential backoff with full jitter between failures.
// Fencing and identity errors stop the loop: retrying cannot fix them.
func (c *NodeClient) Run(ctx context.Context, rc RunConfig) error {
	if rc.Rand == nil {
		rc.Rand = rand.New(rand.NewSource(time.Now().UnixNano()))
	}
	polling := false
	attempt := 0
	var acks []Envelope
	for ctx.Err() == nil {
		var err error
		if polling {
			acks, err = c.PollOnce(ctx, acks)
			if err == nil {
				attempt = 0
				sleep(ctx, rc.PollInterval)
				continue
			}
		} else {
			err = c.Stream(ctx)
			if errors.Is(err, ErrStreamUnsupported) {
				polling = true
				continue
			}
		}
		if errors.Is(err, ErrFenced) || errors.Is(err, ErrUnauthorized) {
			return err
		}
		sleep(ctx, Backoff(attempt, rc.BackoffBase, rc.BackoffMax, rc.Rand))
		attempt++
	}
	return ctx.Err()
}

func sleep(ctx context.Context, d time.Duration) {
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-t.C:
	case <-ctx.Done():
	}
}

// Backoff returns a full-jitter delay for the given attempt:
// uniform in [0, min(max, base·2^attempt)].
func Backoff(attempt int, base, max time.Duration, r *rand.Rand) time.Duration {
	ceiling := max
	if attempt < 62 {
		if c := base << uint(attempt); c > 0 && c < max {
			ceiling = c
		}
	}
	if ceiling <= 0 {
		return 0
	}
	return time.Duration(r.Int63n(int64(ceiling) + 1))
}
