// Package channel is the A0-02 feasibility spike for the Panel ↔ Node control
// channel (§3.1 of the spec): enrollment, mTLS identity, envelope contract,
// control epoch, idempotent redelivery, ordering, and a polling fallback with
// the same semantics. Standard library only.
package channel

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"time"
)

// ProtocolVersion of the control contract implemented here.
const ProtocolVersion = 2

const PreviousProtocolVersion = 1

func supportedVersion(version int) bool {
	return version == ProtocolVersion || version == PreviousProtocolVersion
}

// Message types.
const (
	TypeHello            = "hello"
	TypeHeartbeat        = "heartbeat"
	TypeHeartbeatReceipt = "heartbeat_receipt"
	TypeCommand          = "command"
	TypeAck              = "ack"
	TypeEpochAdvance     = "epoch_advance"
)

// Command and ack states (§3.1). delivered/accepted are not success.
const (
	StateQueued     = "queued"
	StateDelivered  = "delivered"
	StateAccepted   = "accepted"
	StateApplied    = "applied"
	StateFailed     = "failed"
	StateRejected   = "rejected"    // not executed; panel may resend (gap) or must fix (wrong epoch)
	StateNeedsCheck = "needs_check" // node crashed between accept and result: reconcile, never re-run blindly
)

// Envelope is the common wrapper for every message.
type Envelope struct {
	ProtocolVersion int       `json:"protocol_version"`
	ControlEpoch    uint64    `json:"control_epoch"`
	NodeID          string    `json:"node_id"`
	MessageID       string    `json:"message_id"`
	CorrelationID   string    `json:"correlation_id,omitempty"`
	IssuedAt        time.Time `json:"issued_at"`
	Type            string    `json:"type"`

	Command      *Command      `json:"command,omitempty"`
	Ack          *Ack          `json:"ack,omitempty"`
	Hello        *Hello        `json:"hello,omitempty"`
	Heartbeat    *Heartbeat    `json:"heartbeat,omitempty"`
	EpochAdvance *EpochAdvance `json:"epoch_advance,omitempty"`
}

// Command is a typed operation from a closed set. There is no shell command.
type Command struct {
	CommandID      string          `json:"command_id"`
	Seq            uint64          `json:"seq"` // per node, per epoch, starts at 1, no gaps
	Deadline       time.Time       `json:"deadline"`
	Kind           string          `json:"kind"`
	TargetRevision string          `json:"target_revision,omitempty"`
	Checksum       string          `json:"checksum"` // hex SHA-256 of Payload
	Payload        json.RawMessage `json:"payload"`
}

// Ack reports a command result.
type Ack struct {
	CommandID string `json:"command_id"`
	Seq       uint64 `json:"seq"`
	State     string `json:"state"`
	Reason    string `json:"reason,omitempty"`
	Retry     bool   `json:"retry,omitempty"` // rejected but may be resent as is (gap, clock)
}

// Hello opens a session.
type Hello struct {
	ProtocolVersions   []int              `json:"protocol_versions,omitempty"`
	CommandKinds       []string           `json:"command_kinds,omitempty"`
	Engine             EngineCapabilities `json:"engine,omitempty"`
	Capabilities       []string           `json:"capabilities"`
	LastSeq            uint64             `json:"last_seq"`
	ConfigRevision     string             `json:"config_revision"`
	AccessStateVersion uint64             `json:"access_state_version"`
}

// Heartbeat reports liveness and state versions.
type Heartbeat struct {
	ConfigRevision     string `json:"config_revision"`
	AccessStateVersion uint64 `json:"access_state_version"`
	ClockSkewMillis    int64  `json:"clock_skew_ms"`
	AccessHash         string `json:"access_hash,omitempty"`
	ApplyStatus        string `json:"apply_status,omitempty"`
	TimeReliable       bool   `json:"time_reliable"`
}

// EngineCapabilities are observations supplied by the adapter, not guesses
// made by the transport. Empty values mean unknown.
type EngineCapabilities struct {
	AccessAdd      *bool  `json:"access_add,omitempty"`
	AccessRemove   *bool  `json:"access_remove,omitempty"`
	Reload         string `json:"reload,omitempty"`
	Counters       string `json:"counters,omitempty"`
	ActiveSessions string `json:"active_sessions,omitempty"`
}

// EpochAdvance is the only way for a node to accept a higher control epoch.
// It is signed by the offline recovery key (§11.1, MIM-NODE-007), not by the
// online panel identity, so a restored or stale panel cannot bump the epoch.
type EpochAdvance struct {
	NodeID    string    `json:"node_id"`
	NewEpoch  uint64    `json:"new_epoch"`
	IssuedAt  time.Time `json:"issued_at"`
	Signature []byte    `json:"signature"`
}

// SigningBytes is the canonical content covered by the recovery signature.
func (e EpochAdvance) SigningBytes() []byte {
	b, _ := json.Marshal(struct {
		Domain   string    `json:"domain"`
		NodeID   string    `json:"node_id"`
		NewEpoch uint64    `json:"new_epoch"`
		IssuedAt time.Time `json:"issued_at"`
	}{"mimas/epoch-advance/v1", e.NodeID, e.NewEpoch, e.IssuedAt.UTC()})
	return b
}

// PayloadChecksum is the checksum carried by a command.
func PayloadChecksum(p []byte) string {
	s := sha256.Sum256(p)
	return hex.EncodeToString(s[:])
}

// Errors.
var (
	ErrTokenInvalid = errors.New("enrollment token invalid, used or expired")
	ErrIdentity     = errors.New("identity mismatch")
	ErrQueueFull    = errors.New("command queue full")
	ErrUnknownNode  = errors.New("unknown node")
	ErrIncompatible = errors.New("incompatible protocol or capabilities")

	errNotImplemented = errors.New("not implemented")
)
