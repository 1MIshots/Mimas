package journal

import (
	"encoding/json"
	"errors"
	"reflect"
	"testing"
	"time"
)

var wall0 = time.Date(2026, 11, 29, 12, 0, 0, 0, time.UTC)

const ttl = 10 * time.Minute

func clock(wallOffset, bootOffset time.Duration) Clock {
	return Clock{Wall: wall0.Add(wallOffset), Boot: time.Hour + bootOffset, BootID: "boot-a", WallSynced: true}
}

func lease(t *testing.T, user string, version uint64) Lease {
	t.Helper()
	l, err := NewLease(user, version, ttl, wall0.Add(ttl), clock(0, 0))
	if err != nil {
		t.Fatal(err)
	}
	return l
}

func TestLeaseFollowsTheBootClockAndWarnsAtHalfTTL(t *testing.T) {
	l := lease(t, "alice", 1)
	for _, c := range []struct {
		elapsed time.Duration
		state   string
	}{{0, LeaseValid}, {ttl/2 - time.Second, LeaseValid}, {ttl / 2, LeaseWarning}, {ttl - time.Second, LeaseWarning}, {ttl, LeaseExpired}} {
		if got := l.Status(clock(c.elapsed, c.elapsed)); got.State != c.state {
			t.Fatalf("after %v: %+v, want %s", c.elapsed, got, c.state)
		}
	}
}

func TestWallClockGoingBackwardsCannotExtendTheLease(t *testing.T) {
	l := lease(t, "alice", 1)
	got := l.Status(clock(-time.Hour, ttl)) // wall moved back, boot clock passed TTL
	if got.State != LeaseExpired {
		t.Fatalf("backward wall jump extended the lease: %+v", got)
	}
	if got := l.Status(clock(-time.Hour, time.Minute)); got.State != LeaseValid || got.Reason == "" {
		t.Fatalf("unusable wall must be reported while the boot clock governs: %+v", got)
	}
}

func TestWallClockGoingForwardOnlyShortensTheLease(t *testing.T) {
	l := lease(t, "alice", 1)
	if got := l.Status(clock(2*time.Hour, time.Second)); got.State != LeaseExpired {
		t.Fatalf("forward wall jump ignored: %+v", got)
	}
}

func TestPanelDeadlineEarlierThanTTLGoverns(t *testing.T) {
	l, err := NewLease("alice", 1, ttl, wall0.Add(time.Minute), clock(0, 0)) // entitlement ends sooner
	if err != nil {
		t.Fatal(err)
	}
	if got := l.Status(clock(time.Minute, time.Minute)); got.State != LeaseExpired {
		t.Fatalf("panel deadline ignored: %+v", got)
	}
}

func TestAfterRebootOnlyASynchronizedWallClockCounts(t *testing.T) {
	l := lease(t, "alice", 1)
	rebooted := Clock{Wall: wall0.Add(time.Minute), Boot: 5 * time.Second, BootID: "boot-b", WallSynced: true}
	if got := l.Status(rebooted); got.State != LeaseValid {
		t.Fatalf("reboot with a synchronized clock: %+v", got)
	}
	rebooted.Wall = wall0.Add(ttl)
	if got := l.Status(rebooted); got.State != LeaseExpired {
		t.Fatalf("reboot past the wall deadline: %+v", got)
	}
	unsynced := Clock{Wall: wall0.Add(time.Minute), Boot: 5 * time.Second, BootID: "boot-b", WallSynced: false}
	if got := l.Status(unsynced); got.State != LeaseExpired {
		t.Fatalf("reboot without a synchronized clock must not keep access: %+v", got)
	}
	beforeReceipt := Clock{Wall: wall0.Add(-time.Minute), Boot: 5 * time.Second, BootID: "boot-b", WallSynced: true}
	if got := l.Status(beforeReceipt); got.State != LeaseExpired {
		t.Fatalf("reboot with the wall clock before receipt: %+v", got)
	}
}

func TestBootClockRegressionInTheSameBootExpires(t *testing.T) {
	l := lease(t, "alice", 1)
	if got := l.Status(clock(time.Second, -time.Second)); got.State != LeaseExpired {
		t.Fatalf("boot clock went backwards: %+v", got)
	}
}

func TestNewLeaseRefusesUntrustedClockPastDeadlineAndSkew(t *testing.T) {
	unsynced := clock(0, 0)
	unsynced.WallSynced = false
	for name, c := range map[string]struct {
		ttl     time.Duration
		expires time.Time
		now     Clock
		err     error
	}{
		"unsynchronized clock": {ttl, wall0.Add(ttl), unsynced, ErrClockUntrusted},
		"already expired":      {ttl, wall0, clock(0, 0), ErrLeaseExpired},
		"panel far ahead":      {ttl, wall0.Add(ttl + MaxClockSkew + time.Second), clock(0, 0), ErrClockSkew},
		"no ttl":               {0, wall0.Add(ttl), clock(0, 0), ErrInvalidLease},
		"ttl too long":         {MaxLeaseTTL + time.Second, wall0.Add(time.Hour), clock(0, 0), ErrInvalidLease},
		"no boot identity":     {ttl, wall0.Add(ttl), Clock{Wall: wall0, Boot: time.Hour, WallSynced: true}, ErrClockUntrusted},
	} {
		if _, err := NewLease("alice", 1, c.ttl, c.expires, c.now); !errors.Is(err, c.err) {
			t.Fatalf("%s: %v, want %v", name, err, c.err)
		}
	}
	if _, err := NewLease("alice", 1, ttl, wall0.Add(ttl+MaxClockSkew), clock(0, 0)); err != nil {
		t.Fatalf("skew within tolerance refused: %v", err)
	}
}

func TestJournalLeasesAreDurableVersionedAndBlockedDuringRevoke(t *testing.T) {
	store, j := started(t, "alice", "bob")
	if err := j.InstallLease(lease(t, "alice", 2)); err != nil {
		t.Fatal(err)
	}
	if err := j.InstallLease(lease(t, "alice", 1)); !errors.Is(err, ErrInvalidLease) {
		t.Fatalf("older entitlement version accepted: %v", err)
	}
	if err := j.InstallLease(lease(t, "alice", 2)); err != nil { // renewal of the same version
		t.Fatal(err)
	}
	if err := j.BeginRevoke("bob"); err != nil {
		t.Fatal(err)
	}
	if err := j.InstallLease(lease(t, "bob", 1)); !errors.Is(err, ErrRevokePending) {
		t.Fatalf("lease during revoke: %v", err)
	}
	reopened := mustOpen(t, store)
	if got := reopened.LeaseStatus("alice", clock(time.Minute, time.Minute)); got.State != LeaseValid {
		t.Fatalf("lease not durable: %+v", got)
	}
	if got := reopened.LeaseStatus("carol", clock(0, 0)); got.State != LeaseNone {
		t.Fatalf("missing lease: %+v", got)
	}
}

func TestExpiredUsersAndServableUsers(t *testing.T) {
	_, j := started(t, "alice", "bob", "carol")
	for _, u := range []string{"alice", "bob"} {
		if err := j.InstallLease(lease(t, u, 1)); err != nil {
			t.Fatal(err)
		}
	}
	renewed, err := NewLease("bob", 1, ttl, wall0.Add(5*time.Minute+ttl), clock(5*time.Minute, 5*time.Minute))
	if err != nil {
		t.Fatal(err)
	}
	if err := j.InstallLease(renewed); err != nil {
		t.Fatal(err)
	}
	now := clock(ttl, ttl)
	if got := j.ExpiredUsers(now); !reflect.DeepEqual(got, []string{"alice", "carol"}) {
		t.Fatalf("expired = %v (carol has no lease)", got)
	}
	if got := j.ServableUsers(now); !reflect.DeepEqual(got, []string{"bob"}) {
		t.Fatalf("servable = %v", got)
	}
}

func TestExpiryRecordsEventAndRevokeIntentInOneCommit(t *testing.T) {
	store, j := started(t, "alice")
	if err := j.InstallLease(lease(t, "alice", 1)); err != nil {
		t.Fatal(err)
	}
	if err := j.BeginRevokeExpired("alice", clock(time.Minute, time.Minute)); !errors.Is(err, ErrLeaseValid) {
		t.Fatalf("revoke of a valid lease = %v", err)
	}
	store.failSave = func() bool { return true }
	if err := j.BeginRevokeExpired("alice", clock(ttl, ttl)); !errors.Is(err, errCrash) {
		t.Fatal(err)
	}
	if len(j.Events()) != 0 || len(j.Revoking()) != 0 {
		t.Fatal("failed commit left an event or revoke intent")
	}
	store.failSave = nil
	if err := j.BeginRevokeExpired("alice", clock(ttl, ttl)); err != nil {
		t.Fatal(err)
	}
	reopened := mustOpen(t, store)
	events := reopened.Events()
	if !reflect.DeepEqual(reopened.Revoking(), []string{"alice"}) || len(events) != 1 ||
		events[0].Kind != EventLeaseExpired || events[0].User != "alice" || events[0].Reason == "" {
		t.Fatalf("revoking %v, events %+v", reopened.Revoking(), events)
	}
}

func TestAuthorizeRequiresAValidLease(t *testing.T) {
	_, j := started(t)
	if err := j.AuthorizeLeased("alice", clock(0, 0)); !errors.Is(err, ErrLeaseExpired) {
		t.Fatalf("authorize without lease = %v", err)
	}
	if err := j.InstallLease(lease(t, "alice", 1)); err != nil {
		t.Fatal(err)
	}
	if err := j.AuthorizeLeased("alice", clock(ttl, ttl)); !errors.Is(err, ErrLeaseExpired) {
		t.Fatalf("authorize with expired lease = %v", err)
	}
	if err := j.AuthorizeLeased("alice", clock(time.Minute, time.Minute)); err != nil {
		t.Fatal(err)
	}
}

func TestEventLogIsBounded(t *testing.T) {
	_, j := started(t, "alice")
	for i := 0; i < maxEvents+5; i++ {
		if err := j.InstallLease(lease(t, "alice", 1)); err != nil {
			t.Fatal(err)
		}
		if err := j.BeginRevokeExpired("alice", clock(ttl, ttl)); err != nil {
			t.Fatal(err)
		}
		if _, err := j.Finalize("alice", reading("i1", nil)); err != nil {
			t.Fatal(err)
		}
		if err := j.Ack(j.NextSeq() - 1); err != nil {
			t.Fatal(err)
		}
		if err := j.Authorize("alice"); err != nil {
			t.Fatal(err)
		}
	}
	if len(j.Events()) != maxEvents || !j.EventsTruncated() {
		t.Fatalf("events %d, truncated %v", len(j.Events()), j.EventsTruncated())
	}
}

func TestParseUptimeIsExactToHundredths(t *testing.T) {
	got, err := ParseUptime("330855.28 651022.29\n")
	if err != nil || got != 330855*time.Second+280*time.Millisecond {
		t.Fatalf("uptime = %v, %v", got, err)
	}
	for _, bad := range []string{"", "abc 1", "-1.00 2", "1e3 2", "12.345 1", "12.3 1", "12 1"} {
		if _, err := ParseUptime(bad); err == nil {
			t.Fatalf("%q accepted", bad)
		}
	}
}

func TestServableUsersExcludeARevokingUserWithAValidLease(t *testing.T) {
	_, j := started(t, "alice", "bob")
	for _, u := range []string{"alice", "bob"} {
		if err := j.InstallLease(lease(t, u, 1)); err != nil {
			t.Fatal(err)
		}
	}
	if err := j.BeginRevoke("bob"); err != nil {
		t.Fatal(err)
	}
	if got := j.ServableUsers(clock(time.Minute, time.Minute)); !reflect.DeepEqual(got, []string{"alice"}) {
		t.Fatalf("servable = %v", got)
	}
}

func TestFailedLeaseInstallStaysInvisible(t *testing.T) {
	store, j := started(t, "alice")
	store.failSave = func() bool { return true }
	if err := j.InstallLease(lease(t, "alice", 1)); !errors.Is(err, errCrash) {
		t.Fatal(err)
	}
	if got := j.LeaseStatus("alice", clock(time.Minute, time.Minute)); got.State != LeaseNone {
		t.Fatalf("lease visible without a durable write: %+v", got)
	}
}

func engineDoc(t *testing.T, data []byte) (string, map[string]int64) {
	t.Helper()
	var doc struct {
		Format int    `json:"format"`
		BootID string `json:"boot_id"`
		Users  map[string]struct {
			NotAfterBootMS int64 `json:"not_after_boot_ms"`
		} `json:"users"`
	}
	if err := json.Unmarshal(data, &doc); err != nil || doc.Format != 1 {
		t.Fatalf("engine lease document %s: %v", data, err)
	}
	out := map[string]int64{}
	for u, e := range doc.Users {
		out[u] = e.NotAfterBootMS
	}
	return doc.BootID, out
}

func TestEngineLeaseFileHoldsOnlyServableUsersOnTheBootClock(t *testing.T) {
	_, j := started(t, "alice", "bob", "carol", "dave")
	for _, u := range []string{"alice", "bob", "dave"} {
		if err := j.InstallLease(lease(t, u, 1)); err != nil {
			t.Fatal(err)
		}
	}
	if err := j.BeginRevoke("dave"); err != nil {
		t.Fatal(err)
	}
	now := clock(time.Minute, time.Minute)
	data, err := j.SyncEngineLeases(now)
	if err != nil {
		t.Fatal(err)
	}
	boot, users := engineDoc(t, data)
	want := (time.Hour + ttl).Milliseconds() // received boot + TTL
	if boot != "boot-a" || !reflect.DeepEqual(users, map[string]int64{"alice": want, "bob": want}) {
		t.Fatalf("engine leases %s %v (carol has none, dave is revoking)", boot, users)
	}
	if _, users := engineDoc(t, must(j.SyncEngineLeases(clock(ttl, ttl)))); len(users) != 0 {
		t.Fatalf("expired leases written: %v", users)
	}
}

func must(data []byte, err error) []byte {
	if err != nil {
		panic(err)
	}
	return data
}

func TestEngineLeaseFileUsesTheEarlierWallDeadline(t *testing.T) {
	_, j := started(t, "alice")
	l, err := NewLease("alice", 1, ttl, wall0.Add(time.Minute), clock(0, 0)) // panel ends it after 1 min
	if err != nil {
		t.Fatal(err)
	}
	if err := j.InstallLease(l); err != nil {
		t.Fatal(err)
	}
	_, users := engineDoc(t, must(j.SyncEngineLeases(clock(10*time.Second, 10*time.Second))))
	if users["alice"] != (time.Hour + time.Minute).Milliseconds() {
		t.Fatalf("engine deadline %d ignores the panel deadline", users["alice"])
	}
}

func TestRebootRebindsLeaseToTheNewBootClockSoWallSetbackCannotExtend(t *testing.T) {
	store, j := started(t, "alice")
	if err := j.InstallLease(lease(t, "alice", 1)); err != nil {
		t.Fatal(err)
	}
	rebooted := Clock{Wall: wall0.Add(2 * time.Minute), Boot: 30 * time.Second, BootID: "boot-b", WallSynced: true}
	boot, users := engineDoc(t, must(j.SyncEngineLeases(rebooted)))
	first := users["alice"]
	if boot != "boot-b" || first != (30*time.Second+ttl-2*time.Minute).Milliseconds() {
		t.Fatalf("after reboot: %s %d", boot, first)
	}
	reopened := mustOpen(t, store) // the rebinding is durable
	// Set back by one minute but still after receipt: wall-only evaluation would extend.
	setBack := Clock{Wall: wall0.Add(time.Minute), Boot: 40 * time.Second, BootID: "boot-b", WallSynced: true}
	if _, users := engineDoc(t, must(reopened.SyncEngineLeases(setBack))); users["alice"] > first {
		t.Fatalf("wall setback after reboot extended the lease: %d > %d", users["alice"], first)
	}
	if got := reopened.LeaseStatus("alice", Clock{Wall: wall0.Add(time.Minute), Boot: 30*time.Second + ttl - 2*time.Minute, BootID: "boot-b", WallSynced: true}); got.State != LeaseExpired {
		t.Fatalf("rebound lease outlived its deadline: %+v", got)
	}
}

func TestRebootWithoutSynchronizedClockWritesNoLease(t *testing.T) {
	_, j := started(t, "alice")
	if err := j.InstallLease(lease(t, "alice", 1)); err != nil {
		t.Fatal(err)
	}
	unsynced := Clock{Wall: wall0.Add(time.Minute), Boot: 30 * time.Second, BootID: "boot-b", WallSynced: false}
	if _, users := engineDoc(t, must(j.SyncEngineLeases(unsynced))); len(users) != 0 {
		t.Fatalf("lease written without a usable clock: %v", users)
	}
	if _, err := j.SyncEngineLeases(Clock{Wall: wall0, Boot: time.Hour, WallSynced: true}); !errors.Is(err, ErrClockUntrusted) {
		t.Fatalf("engine file without boot identity: %v", err)
	}
}
