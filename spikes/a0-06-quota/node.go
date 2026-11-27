package quota

import (
	"fmt"
	"time"
)

// AuthLease is the time-bounded permission to serve a user on one node
// (AuthorizationLease, MIM-NODE-006). It is not a byte budget and is never
// renewed by the node itself.
type AuthLease struct {
	Node               string    `json:"node"`
	EntitlementVersion uint64    `json:"entitlement_version"`
	Issued             time.Time `json:"issued"`
	Expires            time.Time `json:"expires"`
}

// Inventory is what a node reports during reconciliation.
type Inventory struct {
	Node             string       `json:"node"`
	Lease            *Lease       `json:"lease,omitempty"`
	Closed           []Lease      `json:"closed,omitempty"` // recently closed leases, kept for reconciliation after a restore
	Pending          []UsageBatch `json:"pending"`
	HistoryTruncated bool         `json:"history_truncated"` // lost history cannot prove safe restore
}

// Node is the node-side quota enforcer for one user.
type Node struct {
	ID       string
	RefillAt float64 // refill when remaining ≤ RefillAt × granted

	lease            *Lease
	closing          bool
	rawLast          int64
	counterEpoch     uint64
	seq              uint64
	pending          []UsageBatch
	auth             *AuthLease
	closed           []Lease // bounded history of closed leases
	historyTruncated bool
	Resets           int // counter resets observed: bytes since the previous read are unknown
}

// maxClosedHistory bounds the closed-lease history. It must cover at least the
// backup interval (RPO), so a restore can learn about leases closed after it.
const maxClosedHistory = 32

// NewNode creates a node enforcer.
func NewNode(id string) *Node { return &Node{ID: id, RefillAt: 0.2, counterEpoch: 1} }

// InstallLease installs a new lease or an extension of the current one.
func (n *Node) InstallLease(l Lease) error {
	if l.Node != n.ID {
		return fmt.Errorf("%w: lease for node %q", ErrInvalid, l.Node)
	}
	if n.lease != nil && n.lease.ID == l.ID {
		n.lease.Granted = l.Granted // extension: local usage is authoritative
		n.lease.Used = max(n.lease.Used, l.Used)
		return nil
	}
	if n.lease != nil {
		old := *n.lease
		old.State = LeaseClosed
		n.closed = append(n.closed, old)
		if len(n.closed) > maxClosedHistory {
			n.historyTruncated = true
			n.closed = n.closed[len(n.closed)-maxClosedHistory:]
		}
	}
	cp := l
	n.lease = &cp
	n.closing = false
	return nil
}

// InstallAuth installs an authorization issued by the panel. It cannot come
// from an older entitlement version.
func (n *Node) InstallAuth(a AuthLease) error {
	if a.Node != n.ID {
		return fmt.Errorf("%w: authorization for node %q", ErrInvalid, a.Node)
	}
	if n.auth != nil && a.EntitlementVersion < n.auth.EntitlementVersion {
		return fmt.Errorf("%w: entitlement version %d older than %d", ErrInvalid, a.EntitlementVersion, n.auth.EntitlementVersion)
	}
	cp := a
	n.auth = &cp
	return nil
}

// Collect turns a raw cumulative engine counter into a usage batch.
func (n *Node) Collect(raw int64) *UsageBatch {
	var delta int64
	if raw < n.rawLast { // engine restarted: counter began again from zero
		n.counterEpoch++
		n.Resets++
		delta = raw
	} else {
		delta = raw - n.rawLast
	}
	n.rawLast = raw
	if delta == 0 || n.lease == nil {
		return nil
	}
	n.lease.Used += delta
	n.seq++
	b := UsageBatch{Node: n.ID, Lease: n.lease.ID, CounterEpoch: n.counterEpoch, Seq: n.seq,
		Delta: delta, LeaseUsedTotal: n.lease.Used}
	n.pending = append(n.pending, b)
	return &b
}

// Ack drops batches confirmed by the panel (they are durable there).
func (n *Node) Ack(seq uint64) {
	keep := n.pending[:0]
	for _, b := range n.pending {
		if b.Seq > seq {
			keep = append(keep, b)
		}
	}
	n.pending = keep
}

// Pending returns unacknowledged batches.
func (n *Node) Pending() []UsageBatch { return append([]UsageBatch(nil), n.pending...) }

// Allowed reports whether new connections may be served now.
func (n *Node) Allowed(now time.Time) (bool, string) {
	switch {
	case n.lease == nil:
		return false, "no byte budget"
	case n.closing:
		return false, "budget is being closed"
	case n.lease.Used >= n.lease.Granted:
		return false, "byte budget exhausted"
	case n.auth == nil:
		return false, "no authorization"
	case !now.Before(n.auth.Expires):
		return false, "authorization expired"
	}
	return true, ""
}

// NeedsRefill reports that the remaining budget is at or below the threshold.
func (n *Node) NeedsRefill() bool {
	if n.lease == nil || n.closing {
		return false
	}
	return float64(n.lease.Granted-n.lease.Used) <= n.RefillAt*float64(n.lease.Granted)
}

// AuthWarning is raised from the middle of the authorization lifetime (§8.2).
func (n *Node) AuthWarning(now time.Time) bool {
	if n.auth == nil {
		return true
	}
	half := n.auth.Issued.Add(n.auth.Expires.Sub(n.auth.Issued) / 2)
	return !now.Before(half)
}

// Inventory reports the lease and unacknowledged batches for reconciliation.
func (n *Node) Inventory() Inventory {
	inv := Inventory{Node: n.ID, Pending: n.Pending(), Closed: append([]Lease(nil), n.closed...), HistoryTruncated: n.historyTruncated}
	if n.lease != nil {
		cp := *n.lease
		inv.Lease = &cp
	}
	return inv
}

// CloseRequest stops serving on the current lease and returns its final usage.
func (n *Node) CloseRequest() (LeaseID, int64, bool) {
	if n.lease == nil {
		return "", 0, false
	}
	n.closing = true
	return n.lease.ID, n.lease.Used, true
}
