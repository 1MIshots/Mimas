package quota

import (
	"encoding/json"
	"errors"
	"testing"
)

func TestRestorePreservesLargeBatchIdentity(t *testing.T) {
	l := NewLedger(100*MB, policy, "n1")
	ls := mustGrant(t, l, "n1", 10*MB)
	b := UsageBatch{Node: "n1", Lease: ls.ID, CounterEpoch: 1<<53 + 1, Seq: 1<<53 + 3, LeaseUsedTotal: MB}
	if err := l.Report(b); err != nil {
		t.Fatal(err)
	}
	saved, _ := l.Snapshot()
	r, err := RestoreLedger(saved)
	if err != nil {
		t.Fatal(err)
	}
	// A replay with the same identity must stay a duplicate after restore.
	b.LeaseUsedTotal = 2 * MB
	if err := r.Report(b); err != nil {
		t.Fatal(err)
	}
	if got := r.Totals().Confirmed; got != MB {
		t.Fatalf("batch identity changed during JSON round trip: confirmed %d", got)
	}
}

func TestRestoreRejectsMalformedSnapshot(t *testing.T) {
	l := NewLedger(100*MB, policy, "n1")
	ls := mustGrant(t, l, "n1", 10*MB)
	saved, _ := l.Snapshot()
	for name, edit := range map[string]func(map[string]json.RawMessage){
		"negative usage": func(m map[string]json.RawMessage) {
			bad := ls
			bad.Used = -1
			m["leases"], _ = json.Marshal([]Lease{bad})
		},
		"duplicate lease": func(m map[string]json.RawMessage) { m["leases"], _ = json.Marshal([]Lease{ls, ls}) },
		"unknown state": func(m map[string]json.RawMessage) {
			bad := ls
			bad.State = "forgotten"
			m["leases"], _ = json.Marshal([]Lease{bad})
		},
		"missing counting node": func(m map[string]json.RawMessage) { m["counting"] = json.RawMessage(`""`) },
		"invalid sizing policy": func(m map[string]json.RawMessage) {
			m["policy"] = json.RawMessage(`{"MinGrant":1,"MaxGrant":2,"Fraction":2}`)
		},
		"negative sequence":   func(m map[string]json.RawMessage) { m["seen"] = json.RawMessage(`[["n1",1,-1]]`) },
		"fractional sequence": func(m map[string]json.RawMessage) { m["seen"] = json.RawMessage(`[["n1",1,1.5]]`) },
		"null sequence":       func(m map[string]json.RawMessage) { m["seen"] = json.RawMessage(`[["n1",1,null]]`) },
		"unknown field":       func(m map[string]json.RawMessage) { m["future_unhandled_safety_flag"] = json.RawMessage(`true`) },
	} {
		t.Run(name, func(t *testing.T) {
			var document map[string]json.RawMessage
			json.Unmarshal(saved, &document)
			edit(document)
			input, _ := json.Marshal(document)
			got, err := RestoreLedger(input)
			if !errors.Is(err, ErrInvalid) || got != nil {
				t.Fatalf("malformed backup accepted: ledger=%v error=%v", got != nil, err)
			}
		})
	}
}

func TestFailedReconcileDoesNotPartiallyApplyInventory(t *testing.T) {
	l := NewLedger(100*MB, policy, "n1")
	ls := mustGrant(t, l, "n1", 10*MB)
	saved, _ := l.Snapshot()
	r, _ := RestoreLedger(saved)
	updated := ls
	updated.Used = 3 * MB
	updated.State = LeaseClosed
	foreign := Lease{ID: "foreign", Node: "n2", Granted: MB, State: LeaseClosed}
	if err := r.Reconcile(Inventory{Node: "n1", Closed: []Lease{updated, foreign}}); !errors.Is(err, ErrInvalid) {
		t.Fatalf("foreign inventory accepted: %v", err)
	}
	if got, _ := r.Lease(ls.ID); got.Used != 0 {
		t.Fatalf("rejected inventory changed usage: %d", got.Used)
	}
	if err := r.ExitRecovery("admin"); !errors.Is(err, ErrRecovery) {
		t.Fatalf("rejected inventory allowed leaving recovery: %v", err)
	}
}

func TestReconcileCannotHideTruncatedClosedHistory(t *testing.T) {
	l := NewLedger(100*MB, Policy{MinGrant: MB, MaxGrant: MB, Fraction: 1}, "n1")
	n := NewNode("n1")
	saved, _ := l.Snapshot() // no lease existed at backup time
	for i := 0; i < maxClosedHistory+2; i++ {
		ls := mustGrant(t, l, "n1", MB)
		if err := n.InstallLease(ls); err != nil {
			t.Fatal(err)
		}
		n.Collect(int64(i+1) * MB)
		id, used, _ := n.CloseRequest()
		if err := l.Close(id, used); err != nil {
			t.Fatal(err)
		}
	}
	r, _ := RestoreLedger(saved)
	if err := r.Reconcile(n.Inventory()); !errors.Is(err, ErrRecovery) {
		t.Fatalf("lost lease history was silently accepted: %v", err)
	}
	if err := r.ExitRecovery("admin"); !errors.Is(err, ErrRecovery) {
		t.Fatalf("restore can reissue bytes whose history was lost: %v", err)
	}
}
