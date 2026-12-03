// Package accounting is the node's durable cumulative-counter outbox
// (ADR-0012, MIM-QUOTA-001, part of R12). It neither reads/resets engine
// counters nor sends traffic or grants leases.
package accounting

import "errors"

const MaxPending = 4096
const MaxRights = 1024
const MaxDelivery = 128

var (
	ErrInvalid  = errors.New("invalid accounting operation or state")
	ErrIdentity = errors.New("accounting node or control epoch differs")
	ErrRun      = errors.New("accounting engine run differs")
	ErrCounters = errors.New("incomplete, foreign or regressed counters")
	ErrFull     = errors.New("accounting outbox has no space for the whole reading")
	ErrOverflow = errors.New("accounting sequence, epoch or bytes exhausted")
)

type Identity struct {
	NodeID string
	Epoch  int64
}
type Run struct {
	ID           string
	CounterEpoch int64
}
type Counters struct{ Up, Down int64 }

// Batch matches the panel's /v1/usage wire contract, without importing a
// panel/internal package into the real agent.
type Batch struct {
	Seq           int64  `json:"seq"`
	CounterEpoch  int64  `json:"counter_epoch"`
	EngineRun     string `json:"engine_run"`
	EntitlementID string `json:"entitlement_id"`
	Kind          string `json:"kind"`
	Up            int64  `json:"up"`
	Down          int64  `json:"down"`
	CumUp         int64  `json:"cum_up"`
	CumDown       int64  `json:"cum_down"`
}

type Delivery struct {
	Batches []Batch `json:"batches"`
	store   *Store
	through int64
}

type Status struct {
	Identity          Identity
	Run               Run
	NextSeq, AckedSeq int64
	Pending, Capacity int
}

type state struct {
	Identity          Identity
	Run               Run
	NextSeq, AckedSeq int64
	Capacity          int
	Last              map[string]Counters
	Finals            map[string]Counters
	Pending           []Batch
}
