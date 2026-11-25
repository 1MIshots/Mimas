// Package quota is the A0-06 feasibility spike for traffic quotas (§8.1 of the
// spec): a central ledger that reserves byte budgets (QuotaLease) to nodes,
// idempotent usage accounting with counter epochs, time-bounded
// AuthorizationLease, transfer of the counting node (MIM-QUOTA-004) and
// recovery from an old backup. Standard library only.
package quota

import (
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"sync"
)

// LeaseID identifies a byte budget. IDs are random, never sequential, so a
// ledger restored from an old backup cannot reissue an ID a node already holds.
type LeaseID string

// LeaseState of a budget.
type LeaseState string

const (
	LeaseActive     LeaseState = "active"
	LeaseClosed     LeaseState = "closed"      // node confirmed final usage; remainder released
	LeaseWrittenOff LeaseState = "written_off" // node lost; whole grant counted as consumed by an audited decision
)

// Lease is a byte reservation on one node.
type Lease struct {
	ID      LeaseID    `json:"id"`
	Node    string     `json:"node"`
	Granted int64      `json:"granted"`
	Used    int64      `json:"used"` // cumulative confirmed usage on this lease
	State   LeaseState `json:"state"`
}

// Policy sizes grants: a fraction of the free remainder, clamped to
// [MinGrant, MaxGrant] and never above the free remainder.
type Policy struct {
	MinGrant int64
	MaxGrant int64
	Fraction float64
}

// UsageBatch is one report from a node. (Node, CounterEpoch, Seq) is unique;
// LeaseUsedTotal is cumulative, so reconciliation can use max() safely.
type UsageBatch struct {
	Node           string  `json:"node"`
	Lease          LeaseID `json:"lease"`
	CounterEpoch   uint64  `json:"counter_epoch"`
	Seq            uint64  `json:"seq"`
	Delta          int64   `json:"delta"`
	LeaseUsedTotal int64   `json:"lease_used_total"`
}

// Totals is what the UI shows: free, reserved and confirmed are distinct (§8.1).
type Totals struct {
	Limit     int64 `json:"limit"`
	Confirmed int64 `json:"confirmed"`
	Reserved  int64 `json:"reserved"`
	Free      int64 `json:"free"`
	Overshoot int64 `json:"overshoot"` // confirmed usage above granted budgets (enforcement lag)
}

// AuditEvent records decisions that change money-relevant state.
type AuditEvent struct {
	Action string
	Lease  LeaseID
	Actor  string
	Reason string
	Bytes  int64
}

// Errors.
var (
	ErrExhausted       = errors.New("quota exhausted")
	ErrNotCountingNode = errors.New("node is not the counting node for this entitlement")
	ErrLeaseOpen       = errors.New("node already holds an active lease")
	ErrUnknownLease    = errors.New("unknown lease")
	ErrLeaseNotActive  = errors.New("lease is not active")
	ErrRecovery        = errors.New("ledger is in recovery mode: no new grants until reconciled")
	ErrTransferPending = errors.New("counting-node transfer pending: old node has not confirmed closing")
	ErrInvalid         = errors.New("invalid")

	errNotImplemented = errors.New("not implemented")
)

// Ledger is the central quota ledger for one entitlement.
type Ledger struct {
	mu         sync.Mutex
	limit      int64
	policy     Policy
	confirmed  int64
	leases     map[LeaseID]*Lease
	seen       map[batchKey]bool
	counting   string
	transferTo string
	recovery   bool
	reconciled map[string]bool
	audit      []AuditEvent
}

type batchKey struct {
	node  string
	epoch uint64
	seq   uint64
}

// NewLedger creates a ledger with a single counting node (MVP, §1.1).
func NewLedger(limit int64, p Policy, countingNode string) *Ledger {
	return &Ledger{limit: limit, policy: p, counting: countingNode,
		leases: map[LeaseID]*Lease{}, seen: map[batchKey]bool{}, reconciled: map[string]bool{}}
}

func newLeaseID() LeaseID {
	b := make([]byte, 16)
	if _, err := rand.Read(b); err != nil {
		panic(err)
	}
	return LeaseID("ql_" + hex.EncodeToString(b))
}

// counted is how much of the limit a lease consumes for accounting.
func (ls *Lease) counted() int64 {
	if ls.State == LeaseWrittenOff && ls.Granted > ls.Used {
		return ls.Granted
	}
	return ls.Used
}

func (ls *Lease) reserved() int64 {
	if ls.State != LeaseActive || ls.Used >= ls.Granted {
		return 0
	}
	return ls.Granted - ls.Used
}

func (l *Ledger) totalsLocked() Totals {
	t := Totals{Limit: l.limit}
	for _, ls := range l.leases {
		t.Confirmed += ls.counted()
		t.Reserved += ls.reserved()
		if ls.Used > ls.Granted {
			t.Overshoot += ls.Used - ls.Granted
		}
	}
	t.Free = t.Limit - t.Confirmed - t.Reserved
	return t
}

// size applies the policy to a request; it never exceeds the free remainder.
func (l *Ledger) size(want int64) int64 {
	free := l.totalsLocked().Free
	if free <= 0 {
		return 0
	}
	a := int64(l.policy.Fraction * float64(free))
	if a < l.policy.MinGrant {
		a = l.policy.MinGrant
	}
	if a > l.policy.MaxGrant {
		a = l.policy.MaxGrant
	}
	if need := max(want, l.policy.MinGrant); a > need {
		a = need
	}
	return min(a, free)
}

func (l *Ledger) grantAllowed(node string) error {
	switch {
	case l.recovery:
		return ErrRecovery
	case l.transferTo != "":
		return ErrTransferPending
	case node != l.counting:
		return ErrNotCountingNode
	}
	return nil
}

// Grant reserves a new budget for the counting node.
func (l *Ledger) Grant(node string, want int64) (Lease, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if err := l.grantAllowed(node); err != nil {
		return Lease{}, err
	}
	for _, ls := range l.leases {
		if ls.Node == node && ls.State == LeaseActive {
			return Lease{}, ErrLeaseOpen
		}
	}
	amount := l.size(want)
	if amount <= 0 {
		return Lease{}, ErrExhausted
	}
	ls := &Lease{ID: newLeaseID(), Node: node, Granted: amount, State: LeaseActive}
	l.leases[ls.ID] = ls
	l.audit = append(l.audit, AuditEvent{Action: "grant", Lease: ls.ID, Actor: "system", Bytes: amount})
	return *ls, nil
}

// Extend refills an active lease (the node reached its refill threshold).
func (l *Ledger) Extend(id LeaseID, want int64) (Lease, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	ls, ok := l.leases[id]
	if !ok {
		return Lease{}, ErrUnknownLease
	}
	if ls.State != LeaseActive {
		return Lease{}, ErrLeaseNotActive
	}
	if err := l.grantAllowed(ls.Node); err != nil {
		return Lease{}, err
	}
	amount := l.size(want)
	if amount <= 0 {
		return Lease{}, ErrExhausted
	}
	ls.Granted += amount
	l.audit = append(l.audit, AuditEvent{Action: "extend", Lease: id, Actor: "system", Bytes: amount})
	return *ls, nil
}

// Report records a usage batch. Duplicates are ignored; cumulative totals make
// late or reordered batches safe. Reports on closed or written-off leases are
// accepted for statistics and can only increase usage.
func (l *Ledger) Report(b UsageBatch) error {
	if b.Delta < 0 || b.LeaseUsedTotal < 0 {
		return fmt.Errorf("%w: negative usage", ErrInvalid)
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	ls, ok := l.leases[b.Lease]
	if !ok {
		return ErrUnknownLease
	}
	if ls.Node != b.Node {
		return fmt.Errorf("%w: lease belongs to %q", ErrInvalid, ls.Node)
	}
	k := batchKey{b.Node, b.CounterEpoch, b.Seq}
	if l.seen[k] {
		return nil
	}
	l.seen[k] = true
	if b.LeaseUsedTotal > ls.Used {
		ls.Used = b.LeaseUsedTotal
	}
	return nil
}

// Close finalizes a lease with the node's confirmed final usage and releases
// the remainder. Repeating the same close is a no-op.
func (l *Ledger) Close(id LeaseID, finalUsed int64) error {
	l.mu.Lock()
	defer l.mu.Unlock()
	ls, ok := l.leases[id]
	if !ok {
		return ErrUnknownLease
	}
	switch ls.State {
	case LeaseClosed:
		if finalUsed > ls.Used {
			ls.Used = finalUsed // late bytes after close still count
		}
		return nil
	case LeaseWrittenOff:
		return ErrLeaseNotActive
	}
	if finalUsed < ls.Used {
		return fmt.Errorf("%w: final usage %d below confirmed %d", ErrInvalid, finalUsed, ls.Used)
	}
	ls.Used = finalUsed
	ls.State = LeaseClosed
	l.audit = append(l.audit, AuditEvent{Action: "close", Lease: id, Actor: ls.Node, Bytes: ls.Used})
	return nil
}

// WriteOff is the audited decision for a lost node: the whole unconfirmed
// remainder is counted as consumed. It never returns bytes to the pool.
func (l *Ledger) WriteOff(id LeaseID, actor, reason string) error {
	if actor == "" || reason == "" {
		return fmt.Errorf("%w: write-off needs an actor and a reason", ErrInvalid)
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	ls, ok := l.leases[id]
	if !ok {
		return ErrUnknownLease
	}
	if ls.State != LeaseActive {
		return ErrLeaseNotActive
	}
	bytes := ls.reserved()
	ls.State = LeaseWrittenOff
	l.audit = append(l.audit, AuditEvent{Action: "write_off", Lease: id, Actor: actor, Reason: reason, Bytes: bytes})
	return nil
}

// Totals returns free / reserved / confirmed.
func (l *Ledger) Totals() Totals {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.totalsLocked()
}

// Lease returns a copy of a lease.
func (l *Ledger) Lease(id LeaseID) (Lease, bool) {
	l.mu.Lock()
	defer l.mu.Unlock()
	ls, ok := l.leases[id]
	if !ok {
		return Lease{}, false
	}
	return *ls, true
}

// Audit returns a copy of the audit trail.
func (l *Ledger) Audit() []AuditEvent {
	l.mu.Lock()
	defer l.mu.Unlock()
	return append([]AuditEvent(nil), l.audit...)
}
