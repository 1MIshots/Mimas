package channel

import (
	"context"
	"crypto/rand"
	"crypto/tls"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strconv"
	"sync"
	"time"
)

// PanelConfig configures the control endpoint.
type PanelConfig struct {
	Registry          *Registry
	Epoch             uint64 // the panel's control epoch
	MaxQueue          int    // bounded per-node queue of unacknowledged commands
	CommandTTL        time.Duration
	StreamDisabled    bool // simulate a network that breaks HTTP/2 streaming
	Now               func() time.Time
	HeartbeatTimeout  time.Duration
	MaxClockSkew      time.Duration
	SupportedVersions []int
	Limits            ResourceLimits
}

// Panel is the panel side of the control channel.
type Panel struct {
	cfg         PanelConfig
	mu          sync.Mutex
	queues      map[string]*nodeQueue
	states      map[string]string // command ID → state
	health      map[string]NodeStatus
	peers       map[string]peerContract
	resources   *resourceGate
	queuedBytes int64
}

type nodeQueue struct {
	nextSeq uint64
	pending []Envelope    // unacknowledged commands, ordered by seq
	wake    chan struct{} // closed and replaced whenever something changes
	bytes   int64
	costs   map[string]int64
}

// NewPanel creates a panel endpoint.
func NewPanel(cfg PanelConfig) *Panel {
	if cfg.Now == nil {
		cfg.Now = time.Now
	}
	if cfg.HeartbeatTimeout <= 0 {
		cfg.HeartbeatTimeout = 3 * defaultHeartbeatInterval
	}
	if cfg.MaxClockSkew <= 0 {
		cfg.MaxClockSkew = 2 * time.Minute
	}
	cfg.Limits = normalizedLimits(cfg.Limits)
	return &Panel{cfg: cfg, queues: map[string]*nodeQueue{}, states: map[string]string{}, health: map[string]NodeStatus{}, peers: map[string]peerContract{}, resources: newResourceGate(cfg.Limits)}
}

func randomID(prefix string) string {
	b := make([]byte, 12)
	rand.Read(b)
	return prefix + hex.EncodeToString(b)
}

func (p *Panel) queue(nodeID string) *nodeQueue {
	q, ok := p.queues[nodeID]
	if !ok {
		q = &nodeQueue{nextSeq: 1, wake: make(chan struct{}), costs: map[string]int64{}}
		p.queues[nodeID] = q
	}
	return q
}

func (q *nodeQueue) signal() {
	close(q.wake)
	q.wake = make(chan struct{})
}

// Enqueue adds a typed command for a node and returns its command ID.
func (p *Panel) Enqueue(nodeID, kind string, payload json.RawMessage) (string, error) {
	if !p.cfg.Registry.known(nodeID) {
		return "", fmt.Errorf("%w: %q", ErrUnknownNode, nodeID)
	}
	if len(payload) > maxEnvelopeBytes {
		return "", ErrMessageTooLarge
	}
	// Match the bytes encoding/json actually transmits, including whitespace
	// compaction and HTML escaping. This also takes ownership of the payload.
	payload, err := json.Marshal(payload)
	if err != nil {
		return "", fmt.Errorf("invalid command JSON: %w", err)
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	if peer, known := p.peers[nodeID]; known && !peer.commands[kind] {
		return "", fmt.Errorf("%w: command kind not advertised", ErrIncompatible)
	}
	q := p.queue(nodeID)
	if len(q.pending) >= p.cfg.MaxQueue {
		return "", fmt.Errorf("%w: node %q has %d unacknowledged commands", ErrQueueFull, nodeID, len(q.pending))
	}
	now := p.cfg.Now().UTC()
	id := randomID("cmd-")
	env := Envelope{
		ProtocolVersion: ProtocolVersion, ControlEpoch: p.cfg.Epoch, NodeID: nodeID,
		MessageID: randomID("msg-"), IssuedAt: now, Type: TypeCommand,
		Command: &Command{CommandID: id, Seq: q.nextSeq, Deadline: now.Add(p.cfg.CommandTTL),
			Kind: kind, Checksum: PayloadChecksum(payload), Payload: payload},
	}
	worst := env
	command := *env.Command
	command.Seq = ^uint64(0)
	worst.Command = &command
	worst.IssuedAt = time.Date(9999, 12, 31, 23, 59, 59, 999999999, time.UTC)
	encoded, err := marshalWithinLimit(worst, maxEnvelopeBytes)
	if err != nil {
		return "", err
	}
	cost := int64(len(encoded))
	if cost > p.cfg.Limits.MaxQueueBytesPerNode-q.bytes || cost > p.cfg.Limits.MaxQueueBytes-p.queuedBytes {
		return "", ErrQueueFull
	}
	q.costs[id] = cost
	q.bytes += cost
	p.queuedBytes += cost
	q.pending = append(q.pending, env)
	q.nextSeq++
	p.states[id] = StateQueued
	q.signal()
	return id, nil
}

// CommandState returns the panel's view of a command.
func (p *Panel) CommandState(id string) string {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.states[id]
}

// ServerTLS returns the TLS config for the control endpoint: TLS 1.3, client
// certificates verified against the control CA when presented. Enrollment is
// the only route that works without a client certificate.
func ServerTLS(ca *CA, cert tls.Certificate) *tls.Config {
	return &tls.Config{
		MinVersion:   tls.VersionTLS13,
		Certificates: []tls.Certificate{cert},
		ClientAuth:   tls.VerifyClientCertIfGiven,
		ClientCAs:    ca.Pool(),
		NextProtos:   []string{"h2"},
	}
}

// Handler serves /v1/enroll, /v1/stream and /v1/poll.
func (p *Panel) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /v1/enroll", func(w http.ResponseWriter, r *http.Request) {
		p.admitted(func(w http.ResponseWriter, r *http.Request, _ string) { p.handleEnroll(w, r) }, "", w, r)
	})
	mux.HandleFunc("POST /v1/hello", p.authenticated(p.handleHello))
	mux.HandleFunc("POST /v1/poll", p.authenticated(p.handlePoll))
	mux.HandleFunc("POST /v1/stream", p.authenticated(p.handleStream))
	return mux
}

// authenticated derives the node identity from the verified TLS client
// certificate only. No header or body field can set or override it.
func (p *Panel) authenticated(next func(http.ResponseWriter, *http.Request, string)) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if r.TLS == nil || len(r.TLS.VerifiedChains) == 0 {
			http.Error(w, "client certificate required", http.StatusUnauthorized)
			return
		}
		id, err := p.cfg.Registry.Authorize(r.TLS.VerifiedChains[0][0])
		if err != nil {
			http.Error(w, "node identity not authorized", http.StatusUnauthorized)
			return
		}
		p.admitted(next, id, w, r)
	}
}

type enrollRequest struct {
	Token string `json:"token"`
	CSR   []byte `json:"csr"`
}

type enrollResponse struct {
	Cert []byte `json:"cert"`
	CA   []byte `json:"ca"`
}

func (p *Panel) handleEnroll(w http.ResponseWriter, r *http.Request) {
	var req enrollRequest
	if err := decodeOneJSON(r.Body, 16<<10, &req); err != nil {
		wireRequestError(w, err)
		return
	}
	cert, err := p.cfg.Registry.Enroll(req.Token, req.CSR)
	if err != nil {
		status := http.StatusBadRequest
		if errors.Is(err, ErrTokenInvalid) {
			status = http.StatusForbidden
		}
		http.Error(w, "enrollment refused", status)
		return
	}
	json.NewEncoder(w).Encode(enrollResponse{Cert: cert.Raw, CA: p.cfg.Registry.ca.Cert.Raw})
}

// checkHello validates the session opener. A node at a higher epoch means this
// panel is stale (e.g. restored from an old backup): it is fenced.
func (p *Panel) checkHello(env Envelope, nodeID string) (int, string) {
	switch {
	case env.Type != TypeHello || env.Hello == nil:
		return http.StatusBadRequest, "session must start with hello"
	case env.NodeID != nodeID:
		return http.StatusForbidden, "envelope node_id does not match certificate identity"
	case !supportedVersion(env.ProtocolVersion) && len(env.Hello.ProtocolVersions) == 0:
		return http.StatusUpgradeRequired, "protocol version not supported"
	case env.ControlEpoch > p.cfg.Epoch:
		return http.StatusConflict, "node is at a newer control epoch; this panel is fenced"
	}
	return 0, ""
}

// handleNodeMessage records an ack. Final states leave the queue; a retryable
// rejection keeps the command pending and asks the session to resend it.
func (p *Panel) handleNodeMessage(nodeID string, env Envelope, version int, resend func(string)) error {
	if env.NodeID != nodeID {
		return ErrIdentity
	}
	if env.Type == TypeHeartbeat {
		return p.recordHeartbeat(nodeID, env, version)
	}
	if env.ProtocolVersion != version || env.Type != TypeAck || env.Ack == nil || env.ControlEpoch != p.cfg.Epoch {
		return ErrIncompatible
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	q := p.queue(nodeID)
	idx := -1
	for i, c := range q.pending {
		if c.Command.CommandID == env.Ack.CommandID {
			idx = i
			break
		}
	}
	if idx < 0 {
		return nil // duplicate ack for a finished command
	}
	if env.Ack.Seq != q.pending[idx].Command.Seq {
		return ErrIncompatible
	}
	if env.Ack.State == StateRejected && env.Ack.Retry {
		if resend != nil {
			resend(env.Ack.CommandID)
		}
		return nil
	}
	if env.Ack.State == StateAccepted {
		p.states[env.Ack.CommandID] = StateAccepted
		return nil
	}
	switch env.Ack.State {
	case StateApplied, StateFailed, StateRejected, StateNeedsCheck, "rolled_back":
	default:
		return ErrIncompatible
	}
	p.states[env.Ack.CommandID] = env.Ack.State
	cost := q.costs[env.Ack.CommandID]
	delete(q.costs, env.Ack.CommandID)
	q.bytes -= cost
	p.queuedBytes -= cost
	q.pending = append(q.pending[:idx], q.pending[idx+1:]...)
	q.signal()
	return nil
}

// --- polling transport ---

type pollRequest struct {
	Hello     Envelope   `json:"hello"`
	Acks      []Envelope `json:"acks"`
	Heartbeat *Envelope  `json:"heartbeat,omitempty"`
}

type pollResponse struct {
	Commands []Envelope `json:"commands"`
}

func (p *Panel) handlePoll(w http.ResponseWriter, r *http.Request, nodeID string) {
	req, err := readPollRequest(r.Body)
	if err != nil {
		wireRequestError(w, err)
		return
	}
	contract, code, msg := p.prepareHello(req.Hello, nodeID)
	if code != 0 {
		http.Error(w, msg, code)
		return
	}
	w.Header().Set(protocolHeader, strconv.Itoa(contract.version))
	if req.Heartbeat != nil {
		if err := p.handleNodeMessage(nodeID, *req.Heartbeat, contract.version, nil); err != nil {
			nodeMessageError(w, err)
			return
		}
	}
	for _, a := range req.Acks {
		if err := p.handleNodeMessage(nodeID, a, contract.version, nil); err != nil {
			nodeMessageError(w, err)
			return
		}
	}
	p.mu.Lock()
	q := p.queue(nodeID)
	var out []Envelope
	var data []byte
	for _, command := range q.pending {
		if len(out) >= maxPollEnvelopes {
			break
		}
		candidate := append(append([]Envelope(nil), out...), p.forDelivery(command, contract.version))
		encoded, err := marshalWithinLimit(pollResponse{Commands: candidate}, maxPollReplyBytes)
		if errors.Is(err, ErrMessageTooLarge) && len(out) > 0 {
			break // Leave the remaining commands queued for the next bounded poll.
		}
		if err != nil {
			p.mu.Unlock()
			http.Error(w, "control response cannot be encoded", 500)
			return
		}
		out, data = candidate, encoded
	}
	if len(out) == 0 {
		data = []byte(`{"commands":[]}`)
	}
	for _, command := range out {
		if p.states[command.Command.CommandID] == StateQueued {
			p.states[command.Command.CommandID] = StateDelivered
		}
	}
	p.mu.Unlock()
	w.Header().Set("Content-Type", "application/json")
	w.Write(data)
}

// --- streaming transport (HTTP/2 full duplex, NDJSON both ways) ---

// issued_at describes this delivery, not the time spent queued offline. The
// command's identity, checksum, original deadline and target remain unchanged.
func (p *Panel) forDelivery(env Envelope, version int) Envelope {
	env.ProtocolVersion = version
	env.IssuedAt = p.cfg.Now().UTC()
	return env
}

func (p *Panel) handleStream(w http.ResponseWriter, r *http.Request, nodeID string) {
	if p.cfg.StreamDisabled {
		http.Error(w, "streaming disabled", http.StatusNotFound)
		return
	}
	if r.ProtoMajor != 2 {
		http.Error(w, "HTTP/2 required", http.StatusHTTPVersionNotSupported)
		return
	}
	dec := newEnvelopeDecoder(r.Body)
	var hello Envelope
	if err := dec.Decode(&hello); err != nil {
		wireRequestError(w, err)
		return
	}
	contract, code, msg := p.prepareHello(hello, nodeID)
	if code != 0 {
		http.Error(w, msg, code)
		return
	}
	if readDeadline(r, time.Time{}) != nil {
		return
	}
	flusher, ok := w.(http.Flusher)
	if !ok {
		http.Error(w, "streaming unsupported", http.StatusInternalServerError)
		return
	}
	w.Header().Set("Content-Type", "application/x-ndjson")
	w.Header().Set(protocolHeader, strconv.Itoa(contract.version))
	w.WriteHeader(http.StatusOK)
	flusher.Flush()
	writeDeadline(r, time.Time{})
	ctx, cancel := context.WithCancel(r.Context())
	r = r.WithContext(ctx)

	var smu sync.Mutex
	sent := map[string]bool{} // commands written in this session
	resend := func(id string) {
		smu.Lock()
		delete(sent, id)
		smu.Unlock()
	}

	readErr := make(chan error, 1)
	receipts := make(chan Envelope, 1)
	readDone := make(chan struct{})
	go func() {
		defer close(readDone)
		for {
			if contract.heartbeatReceipts {
				if err := readDeadline(r, time.Now().Add(p.cfg.Limits.FrameReadTimeout)); err != nil {
					readErr <- err
					return
				}
			}
			var env Envelope
			if err := dec.Decode(&env); err != nil {
				readErr <- err
				return
			}
			if !p.resources.frame(nodeID) && r.Context().Value(deadlineKey{}) != nil {
				readErr <- errors.New("frame rate limited")
				return
			}
			if _, err := p.cfg.Registry.Authorize(r.TLS.VerifiedChains[0][0]); err != nil {
				readErr <- err
				return
			}
			if err := p.handleNodeMessage(nodeID, env, contract.version, resend); err != nil {
				readErr <- err
				return
			}
			if env.Type == TypeHeartbeat && contract.heartbeatReceipts {
				receipt := Envelope{ProtocolVersion: contract.version, ControlEpoch: p.cfg.Epoch, NodeID: nodeID, MessageID: randomID("receipt-"), CorrelationID: env.MessageID, IssuedAt: p.cfg.Now().UTC(), Type: TypeHeartbeatReceipt}
				select {
				case receipts <- receipt:
				case <-r.Context().Done():
					return
				}
			}
			p.mu.Lock()
			p.queue(nodeID).signal() // wake the writer, e.g. after a resend request
			p.mu.Unlock()
		}
	}()
	defer func() { cancel(); r.Body.Close(); <-readDone }()

	for {
		if _, err := p.cfg.Registry.Authorize(r.TLS.VerifiedChains[0][0]); err != nil {
			return
		}
		p.mu.Lock()
		q := p.queue(nodeID)
		wake := q.wake
		var batch []Envelope
		smu.Lock()
		pendingIDs := make(map[string]bool, len(q.pending))
		for _, command := range q.pending {
			pendingIDs[command.Command.CommandID] = true
		}
		for id := range sent {
			if !pendingIDs[id] {
				delete(sent, id)
			}
		}
		inFlight := len(sent)
		for _, c := range q.pending {
			if inFlight >= streamCommandWindow {
				break
			}
			if !sent[c.Command.CommandID] {
				batch = append(batch, c)
				sent[c.Command.CommandID] = true
				inFlight++
				if p.states[c.Command.CommandID] == StateQueued {
					p.states[c.Command.CommandID] = StateDelivered
				}
			}
		}
		smu.Unlock()
		p.mu.Unlock()

		for _, c := range batch {
			c = p.forDelivery(c, contract.version)
			if err := p.writeStreamEnvelope(w, r, flusher, c); err != nil {
				return
			}
		}
		if len(batch) > 0 {
			flusher.Flush()
		}
		select {
		case <-wake:
		case receipt := <-receipts:
			if err := p.writeStreamEnvelope(w, r, flusher, receipt); err != nil {
				return
			}
			flusher.Flush()
		case <-readErr:
			return
		case <-r.Context().Done():
			return
		}
	}
}

func (p *Panel) writeStreamEnvelope(w http.ResponseWriter, r *http.Request, flusher http.Flusher, env Envelope) error {
	if err := writeDeadline(r, time.Now().Add(p.cfg.Limits.WriteTimeout)); err != nil {
		return err
	}
	if err := writeEnvelope(w, env); err != nil {
		return err
	}
	flusher.Flush()
	return writeDeadline(r, time.Time{})
}

// known reports whether a node exists.
func (r *Registry) known(id string) bool {
	r.mu.Lock()
	defer r.mu.Unlock()
	_, ok := r.nodes[id]
	return ok
}
