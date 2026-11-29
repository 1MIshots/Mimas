package channel

import (
	"crypto/ed25519"
	"encoding/json"
	"errors"
	"fmt"
	"sync"
	"time"
)

// NodeState is persisted durably by the node before any ack leaves it.
type NodeState struct {
	Epoch              uint64          `json:"epoch"`
	LastSeq            uint64          `json:"last_seq"`
	Journal            map[string]*Ack `json:"journal"` // command_id → latest ack
	ConfigRevision     string          `json:"config_revision"`
	AccessStateVersion uint64          `json:"access_state_version"`
	AccessHash         string          `json:"access_hash"`
	ApplyStatus        string          `json:"apply_status"`
}

// Store persists NodeState atomically.
type Store interface {
	Load() (NodeState, error)
	Save(NodeState) error
}

// Handler executes one command kind. The set of kinds is closed.
type Handler func(c Command, st *NodeState) error

// AgentConfig configures a node agent.
type AgentConfig struct {
	NodeID      string
	Store       Store
	Handlers    map[string]Handler
	RecoveryPub ed25519.PublicKey // pinned at enrollment
	MaxSkew     time.Duration     // reject messages whose issued_at is further from local time
	Now         func() time.Time
	Engine      EngineCapabilities
}

// Agent is the transport-independent command processor of Mimas Node.
type Agent struct {
	operationMu sync.Mutex // serialize commands; a slow handler does not block State
	stateMu     sync.RWMutex
	cfg         AgentConfig
	state       NodeState
}

// NewAgent loads persisted state.
func NewAgent(cfg AgentConfig) (*Agent, error) {
	if cfg.NodeID == "" || cfg.Store == nil || len(cfg.RecoveryPub) != ed25519.PublicKeySize {
		return nil, errors.New("agent: node id, store and recovery key are required")
	}
	if cfg.Now == nil {
		cfg.Now = time.Now
	}
	st, err := cfg.Store.Load()
	if err != nil {
		return nil, fmt.Errorf("agent: load state: %w", err)
	}
	if st.Journal == nil {
		st.Journal = map[string]*Ack{}
	}
	for _, ack := range st.Journal {
		if ack.State == StateAccepted {
			st.ApplyStatus = StateNeedsCheck
			break
		}
	}
	return &Agent{cfg: cfg, state: st}, nil
}

// State returns a copy of the current state.
func (a *Agent) State() NodeState {
	a.stateMu.RLock()
	defer a.stateMu.RUnlock()
	return a.state.clone()
}

// statusSnapshot avoids copying the potentially long command journal on every
// heartbeat. Only committed metadata leaves the state lock.
func (a *Agent) statusSnapshot() NodeState {
	a.stateMu.RLock()
	defer a.stateMu.RUnlock()
	return NodeState{Epoch: a.state.Epoch, LastSeq: a.state.LastSeq,
		ConfigRevision: a.state.ConfigRevision, AccessStateVersion: a.state.AccessStateVersion,
		AccessHash: a.state.AccessHash, ApplyStatus: a.state.ApplyStatus}
}

func (s NodeState) clone() NodeState {
	c := s
	c.Journal = make(map[string]*Ack, len(s.Journal))
	for k, v := range s.Journal {
		ack := *v
		c.Journal[k] = &ack
	}
	return c
}

// Handle processes one inbound envelope and returns the reply (an ack) if any.
// An error means nothing may be acknowledged (e.g. state could not be persisted).
func (a *Agent) Handle(env Envelope) (*Envelope, error) {
	a.operationMu.Lock()
	defer a.operationMu.Unlock()
	switch env.Type {
	case TypeCommand:
		if env.Command == nil {
			return nil, errors.New("agent: command envelope without command")
		}
		ack, err := a.handleCommand(env)
		if err != nil {
			return nil, err
		}
		return a.reply(env, ack), nil
	case TypeEpochAdvance:
		return nil, a.handleAdvance(env)
	default:
		return nil, fmt.Errorf("agent: unexpected message type %q", env.Type)
	}
}

func (a *Agent) reply(in Envelope, ack *Ack) *Envelope {
	return &Envelope{
		ProtocolVersion: in.ProtocolVersion,
		ControlEpoch:    a.state.Epoch,
		NodeID:          a.cfg.NodeID,
		MessageID:       "ack-" + in.MessageID,
		CorrelationID:   in.MessageID,
		IssuedAt:        a.cfg.Now().UTC(),
		Type:            TypeAck,
		Ack:             ack,
	}
}

func (a *Agent) skewed(t time.Time) bool {
	d := a.cfg.Now().Sub(t)
	if d < 0 {
		d = -d
	}
	return a.cfg.MaxSkew > 0 && d > a.cfg.MaxSkew
}

func (a *Agent) handleCommand(env Envelope) (*Ack, error) {
	c := env.Command
	reject := func(retry bool, format string, args ...any) (*Ack, error) {
		return &Ack{CommandID: c.CommandID, Seq: c.Seq, State: StateRejected, Retry: retry,
			Reason: fmt.Sprintf(format, args...)}, nil
	}

	// Message-level checks: nothing is journaled, nothing is consumed.
	switch {
	case !supportedVersion(env.ProtocolVersion):
		return reject(false, "protocol version %d not supported", env.ProtocolVersion)
	case env.NodeID != a.cfg.NodeID:
		return reject(false, "addressed to %q", env.NodeID)
	case a.skewed(env.IssuedAt):
		return reject(true, "clock skew exceeds %s", a.cfg.MaxSkew)
	case env.ControlEpoch < a.state.Epoch:
		return reject(false, "stale control epoch %d < %d", env.ControlEpoch, a.state.Epoch)
	case env.ControlEpoch > a.state.Epoch:
		return reject(false, "control epoch %d requires a signed epoch advance (have %d)", env.ControlEpoch, a.state.Epoch)
	}

	// Idempotency: a known command returns its recorded result, never re-runs.
	if prev, ok := a.state.Journal[c.CommandID]; ok {
		if prev.State == StateAccepted {
			// Crashed between intent and result: outcome unknown.
			next := a.state.clone()
			next.ApplyStatus = StateNeedsCheck
			next.Journal[c.CommandID] = &Ack{CommandID: c.CommandID, Seq: c.Seq, State: StateNeedsCheck,
				Reason: "node restarted while applying; reconcile state before retrying"}
			if err := a.commit(next); err != nil {
				return nil, err
			}
		}
		ack := *a.state.Journal[c.CommandID]
		return &ack, nil
	}

	if PayloadChecksum(c.Payload) != c.Checksum {
		return reject(false, "payload checksum mismatch")
	}
	switch {
	case c.Seq <= a.state.LastSeq:
		return reject(false, "sequence %d already used (last %d)", c.Seq, a.state.LastSeq)
	case c.Seq > a.state.LastSeq+1:
		return reject(true, "gap: expected seq %d", a.state.LastSeq+1)
	}

	// From here the sequence slot is consumed and the outcome is journaled.
	final := func(state, reason string) (*Ack, error) {
		next := a.state.clone()
		next.LastSeq = c.Seq
		next.ApplyStatus = state
		ack := &Ack{CommandID: c.CommandID, Seq: c.Seq, State: state, Reason: reason}
		next.Journal[c.CommandID] = ack
		if err := a.commit(next); err != nil {
			return nil, err
		}
		out := *ack
		return &out, nil
	}
	handler, ok := a.cfg.Handlers[c.Kind]
	if !ok {
		ack, err := final(StateRejected, fmt.Sprintf("unsupported command kind %q", c.Kind))
		return ack, err
	}
	if !a.cfg.Now().Before(c.Deadline) {
		return final(StateFailed, "deadline passed before execution")
	}

	// Persist the intent before executing, so a crash is detectable.
	intent := a.state.clone()
	intent.LastSeq = c.Seq
	intent.ApplyStatus = "applying"
	intent.Journal[c.CommandID] = &Ack{CommandID: c.CommandID, Seq: c.Seq, State: StateAccepted}
	if err := a.commit(intent); err != nil {
		return nil, err
	}

	next := a.state.clone()
	state, reason := StateApplied, ""
	if err := handler(*c, &next); err != nil {
		state, reason = StateFailed, err.Error()
		next = a.state.clone() // a failed handler must not leave partial state
	}
	ack := &Ack{CommandID: c.CommandID, Seq: c.Seq, State: state, Reason: reason}
	next.ApplyStatus = state
	next.Journal[c.CommandID] = ack
	if err := a.commit(next); err != nil {
		return nil, err
	}
	out := *ack
	return &out, nil
}

func (a *Agent) handleAdvance(env Envelope) error {
	ea := env.EpochAdvance
	switch {
	case ea == nil:
		return errors.New("agent: epoch advance missing")
	case !supportedVersion(env.ProtocolVersion):
		return fmt.Errorf("agent: protocol version %d not supported", env.ProtocolVersion)
	case env.NodeID != a.cfg.NodeID || ea.NodeID != a.cfg.NodeID:
		return fmt.Errorf("%w: epoch advance for another node", ErrIdentity)
	case !ed25519.Verify(a.cfg.RecoveryPub, ea.SigningBytes(), ea.Signature):
		return fmt.Errorf("%w: epoch advance signature invalid", ErrIdentity)
	case ea.NewEpoch <= a.state.Epoch:
		return fmt.Errorf("agent: epoch %d is not above current %d", ea.NewEpoch, a.state.Epoch)
	case a.skewed(ea.IssuedAt):
		return errors.New("agent: epoch advance outside clock tolerance")
	}
	next := a.state.clone()
	next.Epoch = ea.NewEpoch
	next.LastSeq = 0
	return a.commit(next)
}

// commit persists first and only then makes the state current.
func (a *Agent) commit(next NodeState) error {
	if err := a.cfg.Store.Save(next); err != nil {
		return fmt.Errorf("agent: persist state: %w", err)
	}
	a.stateMu.Lock()
	a.state = next
	a.stateMu.Unlock()
	return nil
}

// MemStore is an in-memory Store that round-trips through JSON, like a file.
type MemStore struct{ data []byte }

func (m *MemStore) Load() (NodeState, error) {
	var s NodeState
	if m.data == nil {
		return s, nil
	}
	err := json.Unmarshal(m.data, &s)
	return s, err
}

func (m *MemStore) Save(s NodeState) error {
	b, err := json.Marshal(s)
	if err != nil {
		return err
	}
	m.data = b
	return nil
}
