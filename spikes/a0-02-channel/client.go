package channel

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
	"io"
	"math/rand"
	"net"
	"net/http"
	"sort"
	"strconv"
	"sync"
	"time"
)

// Client-side errors.
var (
	ErrStreamUnsupported = errors.New("stream transport unavailable")
	ErrFenced            = errors.New("panel epoch is older than the node's: refusing a stale panel")
	ErrUnauthorized      = errors.New("control endpoint refused node identity")
	errAckDropped        = errors.New("test: ack dropped")
	ErrPeerTimeout       = errors.New("control peer response timeout")
	ErrPeerBusy          = errors.New("control peer admission limited")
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
	body, err := marshalWithinLimit(enrollRequest{Token: token, CSR: csr}, 16<<10)
	if err != nil {
		return tls.Certificate{}, nil, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, baseURL+"/v1/enroll", bytes.NewReader(body))
	if err != nil {
		return tls.Certificate{}, nil, err
	}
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
	if err := decodeOneJSON(resp.Body, 64<<10, &er); err != nil {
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
	poolMu            sync.Mutex
	pool              *controlPool
	BaseURL           string
	HTTP              *http.Client
	Agent             *Agent
	NodeID            string
	Now               func() time.Time
	HeartbeatInterval time.Duration
	HeartbeatTimeout  time.Duration
	RequestTimeout    time.Duration
	SupportedVersions []int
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
	st := c.Agent.statusSnapshot()
	available := versions(c.SupportedVersions)
	preferred := available[0]
	for _, version := range available {
		if version > preferred {
			preferred = version
		}
	}
	var kinds []string
	for kind := range c.Agent.cfg.Handlers {
		kinds = append(kinds, kind)
	}
	sort.Strings(kinds)
	capabilities := []string{"transport.poll", "transport.stream", heartbeatReceiptCapability}
	if _, ok := c.Agent.cfg.Handlers["apply_access_delta"]; ok {
		capabilities = append(capabilities, "access_delta.v1")
	}
	return Envelope{
		ProtocolVersion: preferred, ControlEpoch: st.Epoch, NodeID: c.NodeID,
		MessageID: randomID("hello-"), IssuedAt: c.now().UTC(), Type: TypeHello,
		Hello: &Hello{ProtocolVersions: available, CommandKinds: kinds, Engine: c.Agent.cfg.Engine, Capabilities: capabilities,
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
	case http.StatusUpgradeRequired, http.StatusUnprocessableEntity:
		return ErrIncompatible
	case http.StatusRequestEntityTooLarge:
		return ErrMessageTooLarge
	}
	return fmt.Errorf("control endpoint: status %d", code)
}

type retryAfterError struct{ delay time.Duration }

func (e *retryAfterError) Error() string { return ErrPeerBusy.Error() }
func (e *retryAfterError) Unwrap() error { return ErrPeerBusy }
func responseError(response *http.Response) error {
	if response.StatusCode == 429 || (response.StatusCode == 503 && response.Header.Get("Retry-After") != "") {
		delay := time.Second
		value := response.Header.Get("Retry-After")
		if seconds, err := strconv.ParseInt(value, 10, 64); err == nil && seconds > 0 {
			delay = time.Duration(min(seconds, 30)) * time.Second
		} else if at, err := http.ParseTime(value); err == nil {
			delay = min(30*time.Second, max(time.Second, time.Until(at)))
		}
		return &retryAfterError{delay}
	}
	return statusErr(response.StatusCode)
}

func (c *NodeClient) negotiate(ctx context.Context) (negotiation, error) {
	ctx, cancel := context.WithTimeout(ctx, c.requestTimeout())
	defer cancel()
	var selected negotiation
	body, err := marshalWithinLimit(c.hello(), 64<<10)
	if err != nil {
		return selected, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.BaseURL+"/v1/hello", bytes.NewReader(body))
	if err != nil {
		return selected, err
	}
	req.Header.Set("Content-Type", "application/json")
	resp, err := c.controlHTTP().Do(req)
	if err != nil {
		return selected, err
	}
	defer resp.Body.Close()
	if resp.StatusCode == http.StatusNotFound {
		return selected, ErrIncompatible
	}
	if err := responseError(resp); err != nil {
		return selected, err
	}
	if err := decodeOneJSON(resp.Body, 64<<10, &selected); err != nil {
		return selected, err
	}
	allowed := false
	for _, version := range versions(c.SupportedVersions) {
		if version == selected.ProtocolVersion && supportedVersion(version) {
			allowed = true
		}
	}
	if !allowed || selected.ServerTime.IsZero() || resp.Header.Get(protocolHeader) != strconv.Itoa(selected.ProtocolVersion) {
		return selected, ErrIncompatible
	}
	if !hasCapability(selected.Capabilities, heartbeatReceiptCapability) {
		return selected, ErrIncompatible
	}
	selected.receivedAt = time.Now()
	return selected, nil
}

func (c *NodeClient) sessionHello(version int) Envelope {
	env := c.hello()
	env.ProtocolVersion = version
	env.Hello.ProtocolVersions = []int{version}
	return env
}

func (c *NodeClient) heartbeat(session negotiation) Envelope {
	st := c.Agent.statusSnapshot()
	skew := c.now().Sub(session.ServerTime.Add(time.Since(session.receivedAt)))
	applyStatus := st.ApplyStatus
	if applyStatus == "" {
		applyStatus = "unknown"
	}
	return Envelope{ProtocolVersion: session.ProtocolVersion, ControlEpoch: st.Epoch, NodeID: c.NodeID,
		MessageID: randomID("heartbeat-"), IssuedAt: c.now().UTC(), Type: TypeHeartbeat,
		Heartbeat: &Heartbeat{ConfigRevision: st.ConfigRevision, AccessStateVersion: st.AccessStateVersion,
			AccessHash: st.AccessHash, ApplyStatus: applyStatus, ClockSkewMillis: skew.Milliseconds(),
			TimeReliable: skew <= c.Agent.cfg.MaxSkew && skew >= -c.Agent.cfg.MaxSkew}}
}

func (c *NodeClient) heartbeatInterval() time.Duration {
	if c.HeartbeatInterval <= 0 {
		return defaultHeartbeatInterval
	}
	return c.HeartbeatInterval
}

// Stream runs one streaming session until it ends.
func (c *NodeClient) Stream(ctx context.Context) (resultErr error) {
	ctx, cancel := context.WithCancelCause(ctx)
	defer func() {
		if cause := context.Cause(ctx); errors.Is(cause, ErrPeerTimeout) || errors.Is(cause, ErrMessageTooLarge) {
			resultErr = cause
		}
		cancel(context.Canceled)
	}()
	session, err := c.negotiate(ctx)
	if err != nil {
		return err
	}
	pr, pw := io.Pipe()
	defer pr.Close()
	defer pw.Close()
	out := make(chan Envelope, 16)
	go func() {
		for {
			select {
			case env := <-out:
				if err := writeEnvelope(pw, env); err != nil {
					pw.CloseWithError(err)
					cancel(err)
					return
				}
			case <-ctx.Done():
				pw.CloseWithError(ctx.Err())
				return
			}
		}
	}()
	out <- c.sessionHello(session.ProtocolVersion)

	req, _ := http.NewRequestWithContext(ctx, http.MethodPost, c.BaseURL+"/v1/stream", pr)
	req.Header.Set("Content-Type", "application/x-ndjson")
	headerDeadline := time.AfterFunc(c.requestTimeout(), func() { cancel(ErrPeerTimeout) })
	resp, err := c.controlHTTP().Do(req)
	headerDeadline.Stop()
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.ProtoMajor != 2 && resp.StatusCode == http.StatusOK {
		return ErrStreamUnsupported
	}
	if err := responseError(resp); err != nil {
		return err
	}
	if resp.Header.Get(protocolHeader) != strconv.Itoa(session.ProtocolVersion) {
		return ErrIncompatible
	}
	commands, receipts, readErrors, readDone := c.receiveStream(ctx, resp.Body, session.ProtocolVersion)
	heartbeatsDone := make(chan struct{})
	go func() { defer close(heartbeatsDone); c.monitorPeer(ctx, cancel, session, out, receipts) }()
	defer func() { cancel(context.Canceled); resp.Body.Close(); <-heartbeatsDone; <-readDone }()
	for {
		var env Envelope
		select {
		case env = <-commands:
		case err := <-readErrors:
			return err
		case <-ctx.Done():
			return ctx.Err()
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
	ctx, cancel := context.WithTimeout(ctx, c.requestTimeout())
	defer cancel()
	session, err := c.negotiate(ctx)
	if err != nil {
		return acks, err
	}
	heartbeat := c.heartbeat(session)
	if len(acks) > maxPollEnvelopes {
		return acks, ErrMessageTooLarge
	}
	body, err := marshalWithinLimit(pollRequest{Hello: c.sessionHello(session.ProtocolVersion), Acks: acks, Heartbeat: &heartbeat}, maxPollRequestBytes)
	if err != nil {
		return acks, err
	}
	req, _ := http.NewRequestWithContext(ctx, http.MethodPost, c.BaseURL+"/v1/poll", bytes.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	resp, err := c.controlHTTP().Do(req)
	if err != nil {
		return acks, err
	}
	defer resp.Body.Close()
	if err := responseError(resp); err != nil {
		return acks, err
	}
	if resp.Header.Get(protocolHeader) != strconv.Itoa(session.ProtocolVersion) {
		return acks, ErrIncompatible
	}
	pr, err := readPollResponse(resp.Body)
	if err != nil {
		return acks, err
	}
	for _, env := range pr.Commands {
		if env.ProtocolVersion != session.ProtocolVersion || env.NodeID != c.NodeID || (env.Type != TypeCommand && env.Type != TypeEpochAdvance) || (env.Type == TypeCommand && env.Command == nil) || (env.Type == TypeEpochAdvance && env.EpochAdvance == nil) {
			return acks, ErrIncompatible
		}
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
	if rc.PollInterval <= 0 || rc.PollInterval > c.heartbeatInterval() {
		rc.PollInterval = c.heartbeatInterval()
	}
	if rc.BackoffBase <= 0 {
		rc.BackoffBase = 100 * time.Millisecond
	}
	if rc.BackoffMax <= 0 {
		rc.BackoffMax = 10 * time.Second
	}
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
		if errors.Is(err, ErrFenced) || errors.Is(err, ErrUnauthorized) || errors.Is(err, ErrIncompatible) || errors.Is(err, ErrMessageTooLarge) {
			return err
		}
		if errors.Is(err, ErrPeerTimeout) || errors.Is(err, context.DeadlineExceeded) {
			c.retirePool()
		}
		var busy *retryAfterError
		if errors.As(err, &busy) {
			sleep(ctx, busy.delay)
			continue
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
