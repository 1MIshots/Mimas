package control

import (
	"errors"
	"slices"
	"testing"

	"github.com/1mishots/mimas/panel/internal/entitlements"
	"github.com/1mishots/mimas/panel/internal/recovery"
	"github.com/1mishots/mimas/panel/internal/testagent"
)

// Exercise both paths over the real TLS listener. The second agent misses
// the entire restore and only hears about the new epoch after exit.
func TestFinishRecoveryWithOnlineAndReturningAgents(t *testing.T) {
	e := newEnvTiming(t, fastTiming)
	ctx := testCtx(t)
	right := e.grant("alice", "active", 1)
	online, late := e.agent("online"), e.agent("offline")
	for _, a := range []*testagent.Agent{online, late} {
		if err := a.Sync(ctx); err != nil {
			t.Fatal(err)
		}
	}
	e.asOwner(enterRecovery)
	e.advanceTo(5)
	if err := online.Hello(ctx); err != nil {
		t.Fatal(err)
	}
	mark, err := recovery.Current(ctx, e.pool)
	if err != nil || mark == nil {
		t.Fatalf("missing mark: %v", err)
	}
	if _, err := entitlements.New(e.pool).ConfirmByHand(ctx, right, 1, "verified"); err != nil {
		t.Fatal(err)
	}
	if err := recovery.Finish(ctx, e.pool, mark.RestoreID); !errors.Is(err, recovery.ErrIncomplete) {
		t.Fatalf("silent agent: %v", err)
	}
	if _, err := recovery.DeclareUnreachable(ctx, e.pool, late.NodeID, "00000000-0000-4000-8000-000000000001", "offline"); err != nil {
		t.Fatal(err)
	}
	report, err := recovery.EvidenceReport(ctx, e.pool)
	if err != nil || report.Nodes[0].Reconciled || !report.Nodes[1].Reconciled {
		t.Fatalf("report: %+v %v", report, err)
	}
	if err := recovery.Finish(ctx, e.pool, mark.RestoreID); err != nil {
		t.Fatal(err)
	}
	if denied, err := online.RenewLeases(ctx); err != nil || len(denied) != 1 {
		t.Fatalf("lease before ACK: %v %v", denied, err)
	}
	if err := late.Hello(ctx); err != nil || late.Epoch() != 5 {
		t.Fatalf("late epoch %d: %v", late.Epoch(), err)
	}
	if _, err := late.RenewLeases(ctx); err == nil {
		t.Fatal("late lease before ACK")
	}
	for _, a := range []*testagent.Agent{online, late} {
		before := len(a.Modes())
		if err := a.Sync(ctx); err != nil {
			t.Fatal(err)
		}
		if got := a.Modes()[before:]; !slices.Equal(got, []string{"snapshot", "current"}) {
			t.Fatalf("sync: %v", got)
		}
		e.inSync(a, right)
		if denied, err := a.RenewLeases(ctx); err != nil || len(denied) != 0 {
			t.Fatalf("lease after ACK: %v %v", denied, err)
		}
	}
}
