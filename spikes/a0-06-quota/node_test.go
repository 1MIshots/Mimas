package quota

import (
	"errors"
	"testing"
	"time"
)

var t0 = time.Date(2026, 11, 25, 12, 0, 0, 0, time.UTC)

func nodeWith(t *testing.T, granted int64, authTTL time.Duration) *Node {
	t.Helper()
	n := NewNode("n1")
	if err := n.InstallLease(Lease{ID: "ql_a", Node: "n1", Granted: granted, State: LeaseActive}); err != nil {
		t.Fatal(err)
	}
	if err := n.InstallAuth(AuthLease{Node: "n1", EntitlementVersion: 1, Issued: t0, Expires: t0.Add(authTTL)}); err != nil {
		t.Fatal(err)
	}
	return n
}

func TestCollectProducesDeltas(t *testing.T) {
	n := nodeWith(t, 10*MB, time.Hour)
	b := n.Collect(100)
	if b == nil || b.Delta != 100 || b.LeaseUsedTotal != 100 || b.Lease != "ql_a" {
		t.Fatalf("first batch: %+v", b)
	}
	b = n.Collect(250)
	if b == nil || b.Delta != 150 || b.LeaseUsedTotal != 250 || b.Seq != 2 {
		t.Fatalf("second batch: %+v", b)
	}
	if b := n.Collect(250); b != nil {
		t.Fatalf("no traffic must produce no batch: %+v", b)
	}
}

// §8.1: a reset starts a new counter epoch; deltas are never negative; the gap
// is recorded as uncertainty, not as zero.
func TestCounterResetStartsNewEpoch(t *testing.T) {
	n := nodeWith(t, 10*MB, time.Hour)
	first := n.Collect(1000)
	b := n.Collect(300) // engine restarted, counter starts from 0 again
	if b == nil || b.Delta != 300 || b.CounterEpoch != first.CounterEpoch+1 {
		t.Fatalf("after reset: %+v", b)
	}
	if b.LeaseUsedTotal != 1300 || n.Resets != 1 {
		t.Fatalf("used %d resets %d", b.LeaseUsedTotal, n.Resets)
	}
}

func TestBlocksWhenBudgetExhausted(t *testing.T) {
	n := nodeWith(t, 1000, time.Hour)
	if ok, _ := n.Allowed(t0); !ok {
		t.Fatal("fresh budget must allow")
	}
	n.Collect(1000)
	if ok, why := n.Allowed(t0); ok || why == "" {
		t.Fatalf("exhausted budget allowed: %q", why)
	}
}

func TestNoBudgetNoService(t *testing.T) {
	n := NewNode("n1")
	n.InstallAuth(AuthLease{Node: "n1", Issued: t0, Expires: t0.Add(time.Hour)})
	if ok, _ := n.Allowed(t0); ok {
		t.Fatal("node without a lease allowed traffic")
	}
}

// MIM-NODE-006: authorization ends at its expiry; the node cannot extend it.
func TestAuthorizationExpiresOffline(t *testing.T) {
	n := nodeWith(t, 10*MB, 10*time.Minute)
	if ok, _ := n.Allowed(t0.Add(9 * time.Minute)); !ok {
		t.Fatal("valid authorization refused")
	}
	if ok, why := n.Allowed(t0.Add(10 * time.Minute)); ok || why == "" {
		t.Fatalf("expired authorization still allowed: %q", why)
	}
}

func TestAuthWarningAtHalfTTL(t *testing.T) {
	n := nodeWith(t, 10*MB, 10*time.Minute)
	if n.AuthWarning(t0.Add(4 * time.Minute)) {
		t.Fatal("warning too early")
	}
	if !n.AuthWarning(t0.Add(5 * time.Minute)) {
		t.Fatal("no warning at half TTL")
	}
}

func TestInstallRejectsForeignOrOlder(t *testing.T) {
	n := nodeWith(t, 10*MB, time.Hour)
	if err := n.InstallAuth(AuthLease{Node: "n2", EntitlementVersion: 2, Issued: t0, Expires: t0.Add(time.Hour)}); err == nil {
		t.Fatal("auth for another node installed")
	}
	if err := n.InstallAuth(AuthLease{Node: "n1", EntitlementVersion: 0, Issued: t0, Expires: t0.Add(2 * time.Hour)}); err == nil {
		t.Fatal("older entitlement version extended authorization")
	}
	if err := n.InstallLease(Lease{ID: "ql_b", Node: "n2", Granted: MB, State: LeaseActive}); err == nil {
		t.Fatal("lease for another node installed")
	}
}

func TestExtensionKeepsUsageNewLeaseResets(t *testing.T) {
	n := nodeWith(t, 1000, time.Hour)
	n.Collect(900)
	if !n.NeedsRefill() {
		t.Fatal("refill threshold not reached at 10 % remaining")
	}
	n.InstallLease(Lease{ID: "ql_a", Node: "n1", Granted: 2000, Used: 900, State: LeaseActive})
	if ok, _ := n.Allowed(t0); !ok || n.NeedsRefill() {
		t.Fatal("extension did not take effect")
	}
	b := n.Collect(1000)
	if b.LeaseUsedTotal != 1000 {
		t.Fatalf("extension lost usage: %+v", b)
	}
	n.InstallLease(Lease{ID: "ql_c", Node: "n1", Granted: 500, State: LeaseActive})
	b = n.Collect(1100)
	if b.Lease != "ql_c" || b.LeaseUsedTotal != 100 {
		t.Fatalf("new lease must count from zero: %+v", b)
	}
}

func TestPendingUntilAcked(t *testing.T) {
	n := nodeWith(t, 10*MB, time.Hour)
	n.Collect(100)
	n.Collect(200)
	n.Collect(300)
	if len(n.Pending()) != 3 {
		t.Fatalf("pending %d", len(n.Pending()))
	}
	n.Ack(2)
	if p := n.Pending(); len(p) != 1 || p[0].Seq != 3 {
		t.Fatalf("after ack: %+v", p)
	}
}

func TestCloseRequestCarriesFinalUsage(t *testing.T) {
	n := nodeWith(t, 10*MB, time.Hour)
	n.Collect(4242)
	id, used, ok := n.CloseRequest()
	if !ok || id != "ql_a" || used != 4242 {
		t.Fatalf("close request: %s %d %v", id, used, ok)
	}
	if allowed, _ := n.Allowed(t0); allowed {
		t.Fatal("node keeps serving after requesting close")
	}
}

// --- panel-side renewal ---

func TestRenewRefusesRevokedEntitlement(t *testing.T) {
	ent := Entitlement{Version: 3, Active: true, ValidUntil: t0.Add(30 * 24 * time.Hour)}
	a := &Authorizer{TTL: 6 * time.Hour, Entitlement: func() Entitlement { return ent }}
	got, err := a.Renew("n1", t0, true)
	if err != nil || got.EntitlementVersion != 3 || !got.Expires.Equal(t0.Add(6*time.Hour)) {
		t.Fatalf("renew: %+v %v", got, err)
	}
	ent.Active = false
	if _, err := a.Renew("n1", t0, true); !errors.Is(err, ErrRevoked) {
		t.Fatalf("want ErrRevoked, got %v", err)
	}
}

func TestRenewCappedByEntitlementEnd(t *testing.T) {
	end := t0.Add(time.Hour)
	a := &Authorizer{TTL: 6 * time.Hour, Entitlement: func() Entitlement { return Entitlement{Version: 1, Active: true, ValidUntil: end} }}
	got, err := a.Renew("n1", t0, true)
	if err != nil || !got.Expires.Equal(end) {
		t.Fatalf("expiry must not pass the entitlement end: %+v %v", got, err)
	}
	if _, err := a.Renew("n1", end, true); !errors.Is(err, ErrRevoked) {
		t.Fatalf("renew at end: want ErrRevoked, got %v", err)
	}
}

func TestRenewRefusesUntrustedClock(t *testing.T) {
	a := &Authorizer{TTL: time.Hour, Entitlement: func() Entitlement { return Entitlement{Version: 1, Active: true, ValidUntil: t0.Add(48 * time.Hour)} }}
	if _, err := a.Renew("n1", t0, false); !errors.Is(err, ErrClockUntrusted) {
		t.Fatalf("want ErrClockUntrusted, got %v", err)
	}
}
