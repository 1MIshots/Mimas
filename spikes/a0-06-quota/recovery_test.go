package quota

import (
	"errors"
	"testing"
)

// --- MIM-QUOTA-004: transfer of the counting node ---

func TestTransferWaitsForConfirmedClose(t *testing.T) {
	l := NewLedger(100*MB, policy, "n1")
	old := mustGrant(t, l, "n1", 30*MB) // 25 MB
	if err := l.BeginTransfer("n2"); err != nil {
		t.Fatal(err)
	}
	if _, err := l.Extend(old.ID, MB); !errors.Is(err, ErrTransferPending) {
		t.Fatalf("old node still gets budget: %v", err)
	}
	if _, err := l.Grant("n2", MB); !errors.Is(err, ErrTransferPending) {
		t.Fatalf("new node got budget before old closed: %v", err)
	}
	if err := l.CompleteTransfer(); !errors.Is(err, ErrTransferPending) {
		t.Fatalf("completed without confirmed close: %v", err)
	}
	if s := l.TransferStatus(); s != "pending: usage on n1 not confirmed" {
		t.Fatalf("status %q", s)
	}
	if err := l.Close(old.ID, 10*MB); err != nil {
		t.Fatal(err)
	}
	if err := l.CompleteTransfer(); err != nil {
		t.Fatal(err)
	}
	fresh := mustGrant(t, l, "n2", 100*MB)
	if fresh.Granted != 22*MB+MB/2 { // 25 % of the 90 MB actually left
		t.Fatalf("new node got %d", fresh.Granted)
	}
	if _, err := l.Grant("n1", MB); !errors.Is(err, ErrNotCountingNode) {
		t.Fatalf("old node still counting: %v", err)
	}
	checkInvariant(t, l)
}

func TestTransferFromLostNodeNeedsWriteOff(t *testing.T) {
	l := NewLedger(100*MB, policy, "n1")
	old := mustGrant(t, l, "n1", 30*MB)
	l.Report(UsageBatch{Node: "n1", Lease: old.ID, CounterEpoch: 1, Seq: 1, Delta: 5 * MB, LeaseUsedTotal: 5 * MB})
	l.BeginTransfer("n2")
	if err := l.CompleteTransfer(); !errors.Is(err, ErrTransferPending) {
		t.Fatal("transfer from an unconfirmed node completed")
	}
	if err := l.WriteOff(old.ID, "admin@example", "VPS lost during transfer"); err != nil {
		t.Fatal(err)
	}
	if err := l.CompleteTransfer(); err != nil {
		t.Fatal(err)
	}
	if free := l.Totals().Free; free != 75*MB { // the whole unknown reserve stays spent
		t.Fatalf("free after write-off transfer: %d", free)
	}
}

func TestTransferCannotTargetCurrentNode(t *testing.T) {
	l := NewLedger(100*MB, policy, "n1")
	if err := l.BeginTransfer("n1"); !errors.Is(err, ErrInvalid) {
		t.Fatalf("want ErrInvalid, got %v", err)
	}
}

// --- recovery from an old backup (§11.1, MIM-NODE-007 for quotas) ---

func TestRestoredLedgerStartsInRecoveryAndRefusesGrants(t *testing.T) {
	l := NewLedger(100*MB, policy, "n1")
	mustGrant(t, l, "n1", 10*MB)
	snap, err := l.Snapshot()
	if err != nil {
		t.Fatal(err)
	}
	r, err := RestoreLedger(snap)
	if err != nil {
		t.Fatal(err)
	}
	if !r.InRecovery() {
		t.Fatal("restored ledger is not in recovery mode")
	}
	if _, err := r.Grant("n1", MB); !errors.Is(err, ErrRecovery) {
		t.Fatalf("grant in recovery: %v", err)
	}
	if err := r.ExitRecovery("admin@example"); !errors.Is(err, ErrRecovery) {
		t.Fatalf("left recovery without reconciling the counting node: %v", err)
	}
}

// After the snapshot the node closed its lease and got a new, larger one. The
// restored ledger knows neither. Reconciliation from the node's inventory must
// restore both facts before any new grant.
func TestReconcileAdoptsLeasesUnknownToBackup(t *testing.T) {
	l := NewLedger(100*MB, policy, "n1")
	n := NewNode("n1")
	first := mustGrant(t, l, "n1", 10*MB)
	n.InstallLease(first)
	snap, _ := l.Snapshot() // ← backup taken here

	b := n.Collect(10 * MB)
	l.Report(*b)
	id, used, _ := n.CloseRequest()
	l.Close(id, used)
	second := mustGrant(t, l, "n1", 40*MB) // 22.5 MB, unknown to the backup
	n.InstallLease(second)
	b = n.Collect(15 * MB) // 5 MB on the second lease, its report is lost
	_ = b
	truth := l.Totals()

	r, _ := RestoreLedger(snap) // disaster: the panel is restored from the backup
	if err := r.Reconcile(n.Inventory()); err != nil {
		t.Fatal(err)
	}
	if err := r.ExitRecovery("admin@example"); err != nil {
		t.Fatal(err)
	}
	got := r.Totals()
	if got.Confirmed != truth.Confirmed+5*MB || got.Reserved != truth.Reserved-5*MB {
		t.Fatalf("reconciled %+v, truth (before lost report) %+v", got, truth)
	}
	if ls, ok := r.Lease(first.ID); !ok || ls.State != LeaseClosed || ls.Used != 10*MB {
		t.Fatalf("closed lease not restored: %+v", ls)
	}
	if ls, ok := r.Lease(second.ID); !ok || ls.State != LeaseActive || ls.Granted != second.Granted {
		t.Fatalf("unknown lease not adopted: %+v", ls)
	}
	checkInvariant(t, r)
}

func TestReconcileIsIdempotent(t *testing.T) {
	l := NewLedger(100*MB, policy, "n1")
	n := NewNode("n1")
	ls := mustGrant(t, l, "n1", 10*MB)
	n.InstallLease(ls)
	n.Collect(3 * MB)
	snap, _ := l.Snapshot()
	r, _ := RestoreLedger(snap)
	for i := 0; i < 3; i++ {
		if err := r.Reconcile(n.Inventory()); err != nil {
			t.Fatal(err)
		}
	}
	if got := r.Totals().Confirmed; got != 3*MB {
		t.Fatalf("repeated reconcile changed usage: %d", got)
	}
}

func TestReconcileRejectedOutsideRecovery(t *testing.T) {
	l := NewLedger(100*MB, policy, "n1")
	if err := l.Reconcile(Inventory{Node: "n1"}); !errors.Is(err, ErrInvalid) {
		t.Fatalf("want ErrInvalid, got %v", err)
	}
}

func TestReconcileCannotReassignLeaseOwner(t *testing.T) {
	l := NewLedger(100*MB, policy, "n1")
	ls := mustGrant(t, l, "n1", 10*MB)
	snap, _ := l.Snapshot()
	r, _ := RestoreLedger(snap)
	forged := ls
	forged.Node = "n2"
	if err := r.Reconcile(Inventory{Node: "n2", Lease: &forged}); !errors.Is(err, ErrInvalid) {
		t.Fatalf("lease moved to another node: %v", err)
	}
}

// A backup taken while the node held no active lease forgets everything
// granted and consumed afterwards. Without reconciliation the panel grants
// those bytes a second time; with it, it does not.
func TestNaiveRestoreGrantsSpentBytesAgain(t *testing.T) {
	run := func(reconcile bool) (served int64) {
		l := NewLedger(20*MB, Policy{MinGrant: MB, MaxGrant: 20 * MB, Fraction: 1}, "n1")
		n := NewNode("n1")
		snap, _ := l.Snapshot() // ← backup with no lease at all
		ls, _ := l.Grant("n1", 20*MB)
		n.InstallLease(ls)
		n.Collect(20 * MB) // the whole quota is used...
		served += 20 * MB
		lid, used, _ := n.CloseRequest()
		l.Close(lid, used) // ...and confirmed

		r, _ := RestoreLedger(snap)
		if reconcile {
			r.Reconcile(n.Inventory())
			r.ExitRecovery("admin@example")
		} else {
			r.recovery = false
		}
		if again, err := r.Grant("n1", 20*MB); err == nil {
			n.InstallLease(again)
			n.Collect(20*MB + again.Granted)
			served += again.Granted
		}
		return served
	}
	if got := run(false); got <= 20*MB {
		t.Fatalf("expected the naive restore to overspend, served %d", got)
	}
	if got := run(true); got != 20*MB {
		t.Fatalf("reconciled restore overspent: served %d of 20 MB", got)
	}
}

// A counting node that is unreachable after a restore cannot be reconciled and
// may hold leases the backup never saw. Leaving recovery then needs an audited
// decision with a conservative estimate of that unknown reserve.
func TestDeclareUnreachableUnblocksRecoveryConservatively(t *testing.T) {
	l := NewLedger(100*MB, policy, "n1")
	known := mustGrant(t, l, "n1", 30*MB) // 25 MB, in the backup
	snap, _ := l.Snapshot()
	r, _ := RestoreLedger(snap)
	if err := r.ExitRecovery("admin@example"); !errors.Is(err, ErrRecovery) {
		t.Fatal("left recovery with an unreconciled counting node")
	}
	if err := r.DeclareUnreachable("n1", 0, "admin@example", "VPS gone"); !errors.Is(err, ErrInvalid) {
		t.Fatalf("zero estimate accepted: %v", err)
	}
	if err := r.DeclareUnreachable("n1", 10*MB, "", ""); !errors.Is(err, ErrInvalid) {
		t.Fatalf("unaudited declaration accepted: %v", err)
	}
	// Estimate: authorization TTL × node throughput, decided by the operator.
	if err := r.DeclareUnreachable("n1", 10*MB, "admin@example", "VPS gone; 120 s TTL × 80 MB/s"); err != nil {
		t.Fatal(err)
	}
	if ls, _ := r.Lease(known.ID); ls.State != LeaseWrittenOff {
		t.Fatalf("known lease not written off: %+v", ls)
	}
	tot := r.Totals()
	if tot.Confirmed != 35*MB || tot.Reserved != 0 { // 25 known + 10 unknown, all counted as spent
		t.Fatalf("totals after declaration: %+v", tot)
	}
	if err := r.ExitRecovery("admin@example"); err != nil {
		t.Fatal(err)
	}
	if a := r.Audit(); a[len(a)-2].Action != "declare_unreachable" || a[len(a)-2].Bytes != 10*MB {
		t.Fatalf("declaration not audited: %+v", a[len(a)-2])
	}
	checkInvariant(t, r)
}

func TestDeclareUnreachableOnlyInRecovery(t *testing.T) {
	l := NewLedger(100*MB, policy, "n1")
	if err := l.DeclareUnreachable("n1", MB, "admin@example", "x"); !errors.Is(err, ErrInvalid) {
		t.Fatalf("want ErrInvalid outside recovery, got %v", err)
	}
}
