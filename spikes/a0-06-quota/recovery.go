package quota

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"math"
	"sort"
)

// --- MIM-QUOTA-004: transfer of the counting node ---

// BeginTransfer stops all grants and refills until the old counting node has
// confirmed its final usage (or an audited write-off was made).
func (l *Ledger) BeginTransfer(to string) error {
	l.mu.Lock()
	defer l.mu.Unlock()
	if to == "" || to == l.counting {
		return fmt.Errorf("%w: transfer target must be a different node", ErrInvalid)
	}
	l.transferTo = to
	l.audit = append(l.audit, AuditEvent{Action: "transfer_begin", Actor: "operator", Reason: l.counting + " → " + to})
	return nil
}

func (l *Ledger) oldNodeOpen() bool {
	for _, ls := range l.leases {
		if ls.Node == l.counting && ls.State == LeaseActive {
			return true
		}
	}
	return false
}

// CompleteTransfer switches the counting node once nothing is outstanding on
// the old one. Drain alone does not prove that consumption stopped.
func (l *Ledger) CompleteTransfer() error {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.transferTo == "" {
		return fmt.Errorf("%w: no transfer in progress", ErrInvalid)
	}
	if l.oldNodeOpen() {
		return ErrTransferPending
	}
	l.audit = append(l.audit, AuditEvent{Action: "transfer_complete", Actor: "system", Reason: l.counting + " → " + l.transferTo})
	l.counting, l.transferTo = l.transferTo, ""
	return nil
}

// TransferStatus is what the UI shows ("перенос ожидается / расход не подтверждён").
func (l *Ledger) TransferStatus() string {
	l.mu.Lock()
	defer l.mu.Unlock()
	switch {
	case l.transferTo == "":
		return ""
	case l.oldNodeOpen():
		return "pending: usage on " + l.counting + " not confirmed"
	default:
		return "ready"
	}
}

// --- backup and recovery ---

type snapshot struct {
	Limit      int64         `json:"limit"`
	Policy     Policy        `json:"policy"`
	Leases     []Lease       `json:"leases"`
	Seen       []snapshotKey `json:"seen"`
	Counting   string        `json:"counting"`
	TransferTo string        `json:"transfer_to"`
	Audit      []AuditEvent  `json:"audit"`
}

// Keep the original tuple wire format, but never decode integers through
// interface{} / float64: uint64 identities above 2^53 must round-trip exactly.
type snapshotKey struct {
	Node       string
	Epoch, Seq uint64
}

func (k snapshotKey) MarshalJSON() ([]byte, error) {
	return json.Marshal([3]any{k.Node, k.Epoch, k.Seq})
}

func (k *snapshotKey) UnmarshalJSON(data []byte) error {
	var fields []json.RawMessage
	if err := json.Unmarshal(data, &fields); err != nil || len(fields) != 3 {
		return ErrInvalid
	}
	for _, field := range fields {
		if bytes.Equal(bytes.TrimSpace(field), []byte("null")) {
			return ErrInvalid
		}
	}
	if err := json.Unmarshal(fields[0], &k.Node); err != nil || k.Node == "" {
		return ErrInvalid
	}
	if err := json.Unmarshal(fields[1], &k.Epoch); err != nil {
		return ErrInvalid
	}
	if err := json.Unmarshal(fields[2], &k.Seq); err != nil {
		return ErrInvalid
	}
	return nil
}

func validateLease(ls Lease) error {
	if ls.ID == "" || ls.Node == "" || ls.Granted <= 0 || ls.Used < 0 {
		return ErrInvalid
	}
	switch ls.State {
	case LeaseActive, LeaseClosed, LeaseWrittenOff:
		return nil
	}
	return ErrInvalid
}

func safeLeaseTotals(leases map[LeaseID]*Lease) bool {
	var committed int64
	for _, ls := range leases {
		for _, value := range []int64{ls.counted(), ls.reserved()} {
			if value < 0 || value > math.MaxInt64-committed {
				return false
			}
			committed += value
		}
	}
	return true
}

// Snapshot serializes the ledger for a backup.
func (l *Ledger) Snapshot() ([]byte, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	s := snapshot{Limit: l.limit, Policy: l.policy, Counting: l.counting, TransferTo: l.transferTo, Audit: l.audit}
	for _, ls := range l.leases {
		s.Leases = append(s.Leases, *ls)
	}
	for k := range l.seen {
		s.Seen = append(s.Seen, snapshotKey{k.node, k.epoch, k.seq})
	}
	sort.Slice(s.Leases, func(i, j int) bool { return s.Leases[i].ID < s.Leases[j].ID })
	sort.Slice(s.Seen, func(i, j int) bool {
		a, b := s.Seen[i], s.Seen[j]
		if a.Node != b.Node {
			return a.Node < b.Node
		}
		if a.Epoch != b.Epoch {
			return a.Epoch < b.Epoch
		}
		return a.Seq < b.Seq
	})
	return json.Marshal(s)
}

// RestoreLedger loads a backup. The result is always in recovery mode: the
// backup may predate leases and usage that nodes still hold.
func RestoreLedger(b []byte) (*Ledger, error) {
	var s snapshot
	decoder := json.NewDecoder(bytes.NewReader(b))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&s); err != nil {
		return nil, fmt.Errorf("%w: malformed snapshot", ErrInvalid)
	}
	if err := decoder.Decode(new(any)); err != io.EOF {
		return nil, fmt.Errorf("%w: trailing snapshot data", ErrInvalid)
	}
	if s.Limit < 0 || s.Counting == "" || s.TransferTo == s.Counting || s.Policy.MinGrant <= 0 || s.Policy.MaxGrant < s.Policy.MinGrant || math.IsNaN(s.Policy.Fraction) || s.Policy.Fraction <= 0 || s.Policy.Fraction > 1 {
		return nil, fmt.Errorf("%w: invalid snapshot policy", ErrInvalid)
	}
	l := NewLedger(s.Limit, s.Policy, s.Counting)
	l.transferTo = s.TransferTo
	l.audit = append(s.Audit, AuditEvent{Action: "restore", Actor: "system", Reason: "restored from backup; recovery mode"})
	for i := range s.Leases {
		ls := s.Leases[i]
		if err := validateLease(ls); err != nil {
			return nil, fmt.Errorf("%w: invalid snapshot lease", ErrInvalid)
		}
		if _, duplicate := l.leases[ls.ID]; duplicate {
			return nil, fmt.Errorf("%w: duplicate snapshot lease", ErrInvalid)
		}
		l.leases[ls.ID] = &ls
	}
	if !safeLeaseTotals(l.leases) {
		return nil, fmt.Errorf("%w: snapshot totals overflow", ErrInvalid)
	}
	for _, k := range s.Seen {
		l.seen[batchKey{k.Node, k.Epoch, k.Seq}] = true
	}
	l.recovery = true
	return l, nil
}

// InRecovery reports whether grants are suspended pending reconciliation.
func (l *Ledger) InRecovery() bool {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.recovery
}

// Reconcile merges a node's inventory into a restored ledger. Usage and grant
// sizes only grow (max); unknown leases are adopted; ownership cannot change.
func (l *Ledger) Reconcile(inv Inventory) error {
	l.mu.Lock()
	defer l.mu.Unlock()
	if !l.recovery {
		return fmt.Errorf("%w: reconcile is only allowed in recovery mode", ErrInvalid)
	}
	delete(l.reconciled, inv.Node)
	if inv.Node == "" {
		return fmt.Errorf("%w: missing inventory node", ErrInvalid)
	}
	if inv.HistoryTruncated {
		return fmt.Errorf("%w: closed lease history was truncated", ErrRecovery)
	}
	// Work on copies. A rejected inventory must not partly change usage,
	// ownership, deduplication or the audit trail.
	candidate := make(map[LeaseID]*Lease, len(l.leases))
	for id, ls := range l.leases {
		cp := *ls
		candidate[id] = &cp
	}
	audit := append([]AuditEvent(nil), l.audit...)
	seen := make(map[batchKey]bool, len(l.seen))
	for k, value := range l.seen {
		seen[k] = value
	}
	reported := append([]Lease(nil), inv.Closed...)
	if inv.Lease != nil {
		reported = append(reported, *inv.Lease)
	}
	for _, ls := range reported {
		if validateLease(ls) != nil || ls.Node != inv.Node {
			return fmt.Errorf("%w: inventory of %q lists a lease of %q", ErrInvalid, inv.Node, ls.Node)
		}
		cur, ok := candidate[ls.ID]
		if !ok {
			cp := ls
			candidate[ls.ID] = &cp
			audit = append(audit, AuditEvent{Action: "reconcile_adopt", Lease: ls.ID, Actor: inv.Node, Bytes: ls.Granted})
			continue
		}
		if cur.Node != ls.Node {
			return fmt.Errorf("%w: lease %s belongs to %q", ErrInvalid, ls.ID, cur.Node)
		}
		cur.Granted = max(cur.Granted, ls.Granted)
		cur.Used = max(cur.Used, ls.Used)
		if ls.State == LeaseClosed && cur.State == LeaseActive {
			cur.State = LeaseClosed
		}
	}
	for _, b := range inv.Pending {
		ls, ok := candidate[b.Lease]
		if !ok || b.Node != inv.Node || ls.Node != b.Node || b.Delta < 0 || b.LeaseUsedTotal < 0 {
			return fmt.Errorf("%w: invalid pending usage", ErrInvalid)
		}
		k := batchKey{b.Node, b.CounterEpoch, b.Seq}
		seen[k] = true
		ls.Used = max(ls.Used, b.LeaseUsedTotal)
	}
	if !safeLeaseTotals(candidate) {
		return fmt.Errorf("%w: inventory totals overflow", ErrInvalid)
	}
	l.leases, l.audit, l.seen = candidate, audit, seen
	l.reconciled[inv.Node] = true
	return nil
}

// ExitRecovery resumes grants once the counting node (and a pending transfer
// target) have been reconciled. It is an audited operator decision.
func (l *Ledger) ExitRecovery(actor string) error {
	l.mu.Lock()
	defer l.mu.Unlock()
	if actor == "" {
		return fmt.Errorf("%w: actor required", ErrInvalid)
	}
	if !l.reconciled[l.counting] || (l.transferTo != "" && !l.reconciled[l.transferTo]) {
		return fmt.Errorf("%w: counting node not reconciled", ErrRecovery)
	}
	l.recovery = false
	l.audit = append(l.audit, AuditEvent{Action: "exit_recovery", Actor: actor})
	return nil
}

// DeclareUnreachable is the audited operator decision for a node that cannot
// be reconciled after a restore. All its known active leases are written off
// and an additional unknownBytes — the operator's conservative bound for
// leases granted after the backup — is counted as spent.
func (l *Ledger) DeclareUnreachable(node string, unknownBytes int64, actor, reason string) error {
	if actor == "" || reason == "" || unknownBytes <= 0 {
		return fmt.Errorf("%w: declaration needs an actor, a reason and a positive estimate", ErrInvalid)
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	if !l.recovery {
		return fmt.Errorf("%w: only during recovery; use WriteOff otherwise", ErrInvalid)
	}
	for _, ls := range l.leases {
		if ls.Node == node && ls.State == LeaseActive {
			l.audit = append(l.audit, AuditEvent{Action: "write_off", Lease: ls.ID, Actor: actor, Reason: reason, Bytes: ls.reserved()})
			ls.State = LeaseWrittenOff
		}
	}
	unknown := &Lease{ID: newLeaseID(), Node: node, Granted: unknownBytes, State: LeaseWrittenOff}
	l.leases[unknown.ID] = unknown
	l.audit = append(l.audit, AuditEvent{Action: "declare_unreachable", Lease: unknown.ID, Actor: actor, Reason: reason, Bytes: unknownBytes})
	l.reconciled[node] = true
	return nil
}
