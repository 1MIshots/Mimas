package quota

import (
	"encoding/json"
	"fmt"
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
	Limit      int64        `json:"limit"`
	Policy     Policy       `json:"policy"`
	Leases     []Lease      `json:"leases"`
	Seen       [][3]any     `json:"seen"`
	Counting   string       `json:"counting"`
	TransferTo string       `json:"transfer_to"`
	Audit      []AuditEvent `json:"audit"`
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
		s.Seen = append(s.Seen, [3]any{k.node, k.epoch, k.seq})
	}
	return json.Marshal(s)
}

// RestoreLedger loads a backup. The result is always in recovery mode: the
// backup may predate leases and usage that nodes still hold.
func RestoreLedger(b []byte) (*Ledger, error) {
	var s snapshot
	if err := json.Unmarshal(b, &s); err != nil {
		return nil, err
	}
	l := NewLedger(s.Limit, s.Policy, s.Counting)
	l.transferTo = s.TransferTo
	l.audit = append(s.Audit, AuditEvent{Action: "restore", Actor: "system", Reason: "restored from backup; recovery mode"})
	for i := range s.Leases {
		ls := s.Leases[i]
		l.leases[ls.ID] = &ls
	}
	for _, k := range s.Seen {
		node, _ := k[0].(string)
		epoch, _ := k[1].(float64)
		seq, _ := k[2].(float64)
		l.seen[batchKey{node, uint64(epoch), uint64(seq)}] = true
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
	reported := append([]Lease(nil), inv.Closed...)
	if inv.Lease != nil {
		reported = append(reported, *inv.Lease)
	}
	for _, ls := range reported {
		if ls.Node != inv.Node {
			return fmt.Errorf("%w: inventory of %q lists a lease of %q", ErrInvalid, inv.Node, ls.Node)
		}
		cur, ok := l.leases[ls.ID]
		if !ok {
			cp := ls
			l.leases[ls.ID] = &cp
			l.audit = append(l.audit, AuditEvent{Action: "reconcile_adopt", Lease: ls.ID, Actor: inv.Node, Bytes: ls.Granted})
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
		if ls, ok := l.leases[b.Lease]; ok && ls.Node == b.Node {
			k := batchKey{b.Node, b.CounterEpoch, b.Seq}
			l.seen[k] = true
			ls.Used = max(ls.Used, b.LeaseUsedTotal)
		}
	}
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
