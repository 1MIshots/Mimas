package quota

import (
	"errors"
	"sync"
	"testing"
)

const MB = 1 << 20

var policy = Policy{MinGrant: 1 * MB, MaxGrant: 50 * MB, Fraction: 0.25}

func mustGrant(t *testing.T, l *Ledger, node string, want int64) Lease {
	t.Helper()
	lease, err := l.Grant(node, want)
	if err != nil {
		t.Fatalf("grant %s: %v", node, err)
	}
	return lease
}

func checkInvariant(t *testing.T, l *Ledger) {
	t.Helper()
	tot := l.Totals()
	if tot.Free != tot.Limit-tot.Confirmed-tot.Reserved {
		t.Fatalf("free %d != limit %d - confirmed %d - reserved %d", tot.Free, tot.Limit, tot.Confirmed, tot.Reserved)
	}
	if tot.Confirmed-tot.Overshoot+tot.Reserved > tot.Limit {
		t.Fatalf("grants exceed limit: %+v", tot)
	}
}

func TestGrantFollowsPolicy(t *testing.T) {
	l := NewLedger(100*MB, policy, "n1")
	lease := mustGrant(t, l, "n1", 80*MB)
	if lease.Granted != 25*MB { // 25 % of 100 MB free, below MaxGrant
		t.Fatalf("granted %d", lease.Granted)
	}
	if tot := l.Totals(); tot.Reserved != 25*MB || tot.Free != 75*MB {
		t.Fatalf("totals %+v", tot)
	}
	checkInvariant(t, l)
}

func TestGrantNeverExceedsFree(t *testing.T) {
	l := NewLedger(3*MB, Policy{MinGrant: 2 * MB, MaxGrant: 50 * MB, Fraction: 0.1}, "n1")
	lease := mustGrant(t, l, "n1", 10*MB)
	if lease.Granted != 2*MB {
		t.Fatalf("min grant: %d", lease.Granted)
	}
	l.Report(UsageBatch{Node: "n1", Lease: lease.ID, CounterEpoch: 1, Seq: 1, Delta: 2 * MB, LeaseUsedTotal: 2 * MB})
	if err := l.Close(lease.ID, 2*MB); err != nil {
		t.Fatal(err)
	}
	last := mustGrant(t, l, "n1", 10*MB)
	if last.Granted != 1*MB { // only 1 MB left, below MinGrant: grant the remainder
		t.Fatalf("remainder grant: %d", last.Granted)
	}
	l.Report(UsageBatch{Node: "n1", Lease: last.ID, CounterEpoch: 1, Seq: 2, Delta: 1 * MB, LeaseUsedTotal: 1 * MB})
	l.Close(last.ID, 1*MB)
	if _, err := l.Grant("n1", 1); !errors.Is(err, ErrExhausted) {
		t.Fatalf("want ErrExhausted, got %v", err)
	}
	checkInvariant(t, l)
}

func TestOnlyCountingNodeGetsBudget(t *testing.T) {
	l := NewLedger(100*MB, policy, "n1")
	if _, err := l.Grant("n2", MB); !errors.Is(err, ErrNotCountingNode) {
		t.Fatalf("want ErrNotCountingNode, got %v", err)
	}
}

func TestOneActiveLeasePerNodeExtendInstead(t *testing.T) {
	l := NewLedger(100*MB, policy, "n1")
	lease := mustGrant(t, l, "n1", MB)
	if _, err := l.Grant("n1", MB); !errors.Is(err, ErrLeaseOpen) {
		t.Fatalf("want ErrLeaseOpen, got %v", err)
	}
	ext, err := l.Extend(lease.ID, 10*MB)
	if err != nil {
		t.Fatal(err)
	}
	if ext.Granted <= lease.Granted {
		t.Fatalf("extend did not grow the lease: %d → %d", lease.Granted, ext.Granted)
	}
	checkInvariant(t, l)
}

// MIM-QUOTA-001: a repeated batch does not double the bytes.
func TestReportIsIdempotent(t *testing.T) {
	l := NewLedger(100*MB, policy, "n1")
	lease := mustGrant(t, l, "n1", MB)
	b := UsageBatch{Node: "n1", Lease: lease.ID, CounterEpoch: 1, Seq: 1, Delta: 3 * MB / 4, LeaseUsedTotal: 3 * MB / 4}
	for i := 0; i < 3; i++ {
		if err := l.Report(b); err != nil {
			t.Fatal(err)
		}
	}
	if got := l.Totals().Confirmed; got != 3*MB/4 {
		t.Fatalf("confirmed %d after duplicate reports", got)
	}
}

func TestReportRejectsNegativeDelta(t *testing.T) {
	l := NewLedger(100*MB, policy, "n1")
	lease := mustGrant(t, l, "n1", MB)
	if err := l.Report(UsageBatch{Node: "n1", Lease: lease.ID, CounterEpoch: 1, Seq: 1, Delta: -5}); !errors.Is(err, ErrInvalid) {
		t.Fatalf("want ErrInvalid, got %v", err)
	}
}

func TestOvershootIsVisibleNotHidden(t *testing.T) {
	l := NewLedger(10*MB, Policy{MinGrant: MB, MaxGrant: 2 * MB, Fraction: 1}, "n1")
	lease := mustGrant(t, l, "n1", 2*MB)
	// Enforcement lag: the node reports 2.5 MB on a 2 MB budget.
	l.Report(UsageBatch{Node: "n1", Lease: lease.ID, CounterEpoch: 1, Seq: 1, Delta: 5 * MB / 2, LeaseUsedTotal: 5 * MB / 2})
	tot := l.Totals()
	if tot.Overshoot != MB/2 || tot.Confirmed != 5*MB/2 || tot.Reserved != 0 {
		t.Fatalf("overshoot accounting: %+v", tot)
	}
	checkInvariant(t, l)
}

func TestCloseReleasesRemainderOnce(t *testing.T) {
	l := NewLedger(100*MB, policy, "n1")
	lease := mustGrant(t, l, "n1", 10*MB) // demand-limited: 10 MB
	l.Report(UsageBatch{Node: "n1", Lease: lease.ID, CounterEpoch: 1, Seq: 1, Delta: 5 * MB, LeaseUsedTotal: 5 * MB})
	if err := l.Close(lease.ID, 6*MB); err != nil { // 1 MB more arrived with the close
		t.Fatal(err)
	}
	if err := l.Close(lease.ID, 6*MB); err != nil { // lost ACK → node repeats close
		t.Fatalf("repeated close: %v", err)
	}
	tot := l.Totals()
	if tot.Confirmed != 6*MB || tot.Reserved != 0 || tot.Free != 94*MB {
		t.Fatalf("after close: %+v", tot)
	}
}

func TestCloseCannotShrinkConfirmedUsage(t *testing.T) {
	l := NewLedger(100*MB, policy, "n1")
	lease := mustGrant(t, l, "n1", 10*MB)
	l.Report(UsageBatch{Node: "n1", Lease: lease.ID, CounterEpoch: 1, Seq: 1, Delta: 5 * MB, LeaseUsedTotal: 5 * MB})
	if err := l.Close(lease.ID, 4*MB); !errors.Is(err, ErrInvalid) {
		t.Fatalf("want ErrInvalid, got %v", err)
	}
}

// §8.1: an unreachable node's reserve is not released by a timer.
func TestLostNodeReserveStaysLockedUntilAuditedWriteOff(t *testing.T) {
	l := NewLedger(100*MB, policy, "n1")
	lease := mustGrant(t, l, "n1", 30*MB) // policy caps at 25 % of free = 25 MB
	l.Report(UsageBatch{Node: "n1", Lease: lease.ID, CounterEpoch: 1, Seq: 1, Delta: 5 * MB, LeaseUsedTotal: 5 * MB})
	// There is no TTL-based release API at all; reserve remains until a decision.
	if tot := l.Totals(); tot.Reserved != 20*MB {
		t.Fatalf("reserve changed without decision: %+v", tot)
	}
	if err := l.WriteOff(lease.ID, "admin@example", "VPS lost, provider confirmed deletion"); err != nil {
		t.Fatal(err)
	}
	tot := l.Totals()
	if tot.Confirmed != 25*MB || tot.Reserved != 0 { // conservative: whole grant counted as spent
		t.Fatalf("write-off must be conservative: %+v", tot)
	}
	audit := l.Audit()
	if len(audit) == 0 || audit[len(audit)-1].Action != "write_off" || audit[len(audit)-1].Actor != "admin@example" || audit[len(audit)-1].Bytes != 20*MB {
		t.Fatalf("write-off not audited: %+v", audit)
	}
	if err := l.Report(UsageBatch{Node: "n1", Lease: lease.ID, CounterEpoch: 1, Seq: 2, Delta: MB, LeaseUsedTotal: 6 * MB}); err != nil {
		t.Fatalf("late report after write-off must be accepted for statistics: %v", err)
	}
	if got := l.Totals().Confirmed; got != 25*MB {
		t.Fatalf("late report inside the written-off grant double-counted: %d", got)
	}
}

func TestWriteOffRequiresActorAndReason(t *testing.T) {
	l := NewLedger(100*MB, policy, "n1")
	lease := mustGrant(t, l, "n1", MB)
	if err := l.WriteOff(lease.ID, "", ""); !errors.Is(err, ErrInvalid) {
		t.Fatalf("want ErrInvalid, got %v", err)
	}
}

// MIM-QUOTA-002: concurrent grants never exceed the budget.
func TestConcurrentExtendsNeverExceedLimit(t *testing.T) {
	l := NewLedger(100*MB, Policy{MinGrant: MB, MaxGrant: 7 * MB, Fraction: 0.5}, "n1")
	lease := mustGrant(t, l, "n1", MB)
	var wg sync.WaitGroup
	for i := 0; i < 64; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for j := 0; j < 20; j++ {
				l.Extend(lease.ID, 7*MB)
			}
		}()
	}
	wg.Wait()
	tot := l.Totals()
	if tot.Reserved > tot.Limit || tot.Free < 0 {
		t.Fatalf("concurrent extends over-granted: %+v", tot)
	}
	checkInvariant(t, l)
}
