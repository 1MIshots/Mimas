// Package journal durably records command attempts and results on a node
// (ADR-0012, ADR-0021, R12). It does not execute engine operations or grant
// access: the agent must enforce leases and boot-clock deadlines separately.
package journal

import (
	"errors"
	"time"
)

const MaxEntries = 256

var (
	ErrIdentity = errors.New("journal identity or control epoch does not match")
	ErrInvalid  = errors.New("invalid journal operation")
	ErrReplay   = errors.New("command is below the durable high-water mark")
	ErrConflict = errors.New("command number, identity or result conflicts")
	ErrFull     = errors.New("command journal is full")
	ErrNotFound = errors.New("command is not in the journal")
)

type Identity struct {
	NodeID string
	Epoch  int64
}

type Ref struct {
	ID    string
	Seq   int64
	Epoch int64
}

type Command struct {
	Ref
	Kind        string
	PayloadHash [32]byte
	Deadline    time.Time
}

type State string

const (
	NeedsCheck State = "needs_check"
	Applied    State = "applied"
	Failed     State = "failed"
)

type Result struct {
	State  State
	Reason string
}

type Entry struct {
	Command
	Result
	Confirmed bool
}

// Permit exists only after a new attempt's intent has committed. It cannot
// be reconstructed from a reopened journal. Possession allows one attempt,
// not bypassing the agent's deadline, epoch or AuthorizationLease checks.
type Permit struct {
	store *Store
	ref   Ref
}

type Receipt struct {
	Entry
	Permit *Permit // nil for a replay or an uncertain old attempt
}

type Stats struct {
	Identity
	HighWater int64
	Floor     int64
	Entries   int
}
