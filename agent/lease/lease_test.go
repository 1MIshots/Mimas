package lease

import (
	"encoding/json"
	"errors"
	"testing"
	"time"
)

const (
	bootA  = "11111111-1111-4111-8111-111111111111"
	bootB  = "22222222-2222-4222-8222-222222222222"
	ttl    = time.Hour
	maxTTL = 24 * time.Hour
)

var t0 = time.Date(2026, 12, 3, 12, 0, 0, 0, time.UTC)

// at is a node clock reading: wall time t0+wall, boot clock boot, boot id.
func at(wall, boot time.Duration, id string, synced bool) Clock {
	return Clock{Wall: t0.Add(wall), Boot: boot, BootID: id, WallSynced: synced}
}

func grant(expires time.Duration) Grant {
	return Grant{User: "alice", Version: 7, TTL: ttl, Expires: t0.Add(expires)}
}

func accepted(t *testing.T) Lease {
	t.Helper()
	l, err := Accept(grant(ttl), maxTTL, at(0, 1000*time.Second, bootA, true))
	if err != nil {
		t.Fatal(err)
	}
	return l
}

func mustState(t *testing.T, l Lease, now Clock, state State, remaining time.Duration) Status {
	t.Helper()
	s := l.Status(now)
	if s.State != state || s.Remaining != remaining {
		t.Fatalf("status at %+v = %+v, want %s with %v remaining", now, s, state, remaining)
	}
	return s
}

func TestAcceptRecordsBothClocksAndRefusesUntrustedInput(t *testing.T) {
	l := accepted(t)
	want := Lease{User: "alice", Version: 7, TTL: ttl, Expires: t0.Add(ttl), ReceivedWall: t0,
		BootID: bootA, BoundBoot: 1000 * time.Second, NotAfterBoot: 1000*time.Second + ttl}
	if l != want {
		t.Fatalf("accepted %+v, want %+v", l, want)
	}
	now := at(0, 1000*time.Second, bootA, true)
	cases := []struct {
		name   string
		g      Grant
		max    time.Duration
		now    Clock
		reason error
	}{
		{"unsynchronized wall clock", grant(ttl), maxTTL, at(0, time.Second, bootA, false), ErrClockUntrusted},
		{"unknown boot", grant(ttl), maxTTL, at(0, time.Second, "", true), ErrClockUntrusted},
		{"negative boot clock", grant(ttl), maxTTL, at(0, -time.Nanosecond, bootA, true), ErrClockUntrusted},
		{"deadline already passed", grant(0), maxTTL, now, ErrExpired},
		{"deadline in the past", grant(-time.Second), maxTTL, now, ErrExpired},
		{"deadline beyond TTL plus skew", grant(ttl + MaxClockSkew + time.Nanosecond), maxTTL, now, ErrClockSkew},
		{"no user", Grant{TTL: ttl, Expires: t0.Add(ttl)}, maxTTL, now, ErrInvalidLease},
		{"zero TTL", Grant{User: "alice", Expires: t0.Add(ttl)}, maxTTL, now, ErrInvalidLease},
		{"TTL above the configured limit", grant(ttl), ttl - time.Nanosecond, now, ErrInvalidLease},
		{"no configured limit", grant(ttl), 0, now, ErrInvalidLease},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			if l, err := Accept(c.g, c.max, c.now); !errors.Is(err, c.reason) || l != (Lease{}) {
				t.Fatalf("Accept = %+v, %v; want %v", l, err, c.reason)
			}
		})
	}
	// The skew bound is inclusive; such a lease still lasts at most its TTL.
	l, err := Accept(grant(ttl+MaxClockSkew), maxTTL, now)
	if err != nil || l.NotAfterBoot-l.BoundBoot != ttl {
		t.Fatalf("lease at the skew bound: %+v %v", l, err)
	}
}

func TestBootClockGovernsWithinOneBoot(t *testing.T) {
	l := accepted(t)
	mustState(t, l, at(0, 1000*time.Second, bootA, true), Valid, ttl)
	mustState(t, l, at(ttl/2-time.Nanosecond, 1000*time.Second+ttl/2-time.Nanosecond, bootA, true), Valid, ttl/2+time.Nanosecond)
	mustState(t, l, at(ttl/2, 1000*time.Second+ttl/2, bootA, true), Warning, ttl/2)
	mustState(t, l, at(ttl-time.Nanosecond, 1000*time.Second+ttl-time.Nanosecond, bootA, true), Warning, time.Nanosecond)
	s := mustState(t, l, at(ttl, 1000*time.Second+ttl, bootA, true), Expired, 0)
	if s.Reason != "lease lifetime ended" {
		t.Fatalf("expiry reason %q", s.Reason)
	}
	// An unusable wall clock does not stop the boot clock.
	mustState(t, l, at(0, 1000*time.Second+ttl, bootA, false), Expired, 0)
}

func TestWallClockSetBackNeverExtendsWithinOneBoot(t *testing.T) {
	l := accepted(t)
	boot := 1000*time.Second + 40*time.Minute // 40 minutes really passed
	for _, c := range []struct {
		name   string
		wall   time.Duration
		synced bool
	}{
		{"behind the receipt, synchronized", -time.Hour, true},
		{"behind the receipt, unsynchronized", -time.Hour, false},
		{"after the receipt, synchronized", 10 * time.Minute, true},
		{"after the receipt, unsynchronized", 10 * time.Minute, false},
	} {
		t.Run(c.name, func(t *testing.T) {
			mustState(t, l, at(c.wall, boot, bootA, c.synced), Warning, 20*time.Minute)
			mustState(t, l, at(c.wall, 1000*time.Second+ttl, bootA, c.synced), Expired, 0)
		})
	}
}

func TestSynchronizedWallClockForwardOnlyShortens(t *testing.T) {
	l := accepted(t)
	mustState(t, l, at(50*time.Minute, 1000*time.Second+10*time.Minute, bootA, true), Warning, 10*time.Minute)
	mustState(t, l, at(2*time.Hour, 1000*time.Second+10*time.Minute, bootA, true), Expired, 0)
	// Unsynchronized wall time is ignored, also when it is ahead.
	mustState(t, l, at(2*time.Hour, 1000*time.Second+10*time.Minute, bootA, false), Valid, 50*time.Minute)
}

func TestPanelDeadlineBoundsTheBootClock(t *testing.T) {
	// Delivered late: the panel deadline is 20 minutes after receipt.
	l, err := Accept(grant(20*time.Minute), maxTTL, at(0, 1000*time.Second, bootA, true))
	if err != nil {
		t.Fatal(err)
	}
	if l.NotAfterBoot != 1000*time.Second+20*time.Minute {
		t.Fatalf("boot deadline %v ignores the panel deadline", l.NotAfterBoot)
	}
	// Without a usable wall clock the boot clock alone still ends it there.
	mustState(t, l, at(-time.Hour, 1000*time.Second+19*time.Minute, bootA, false), Warning, time.Minute)
	mustState(t, l, at(-time.Hour, 1000*time.Second+20*time.Minute, bootA, false), Expired, 0)
}

func TestBootClockBackwardsExpires(t *testing.T) {
	l := accepted(t)
	s := mustState(t, l, at(time.Minute, 1000*time.Second-time.Nanosecond, bootA, true), Expired, 0)
	if s.Reason != "boot clock went backwards" {
		t.Fatalf("reason %q", s.Reason)
	}
}

// persisted is the lease as a restarted agent loads it from disk.
func persisted(t *testing.T, l Lease) Lease {
	t.Helper()
	data, err := json.Marshal(l)
	if err != nil {
		t.Fatal(err)
	}
	var out Lease
	if err := json.Unmarshal(data, &out); err != nil {
		t.Fatal(err)
	}
	if out != l {
		t.Fatalf("lease changed on disk: %+v != %+v", out, l)
	}
	return out
}

func TestRebootWithSynchronizedClockRebindsAndThenIgnoresSetback(t *testing.T) {
	l := persisted(t, accepted(t))
	// Rebooted 15 minutes after receipt; the new boot clock reads 30 s.
	now := at(15*time.Minute, 30*time.Second, bootB, true)
	s := mustState(t, l, now, Valid, 45*time.Minute)
	if s.Reason != "after reboot: synchronized wall clock only" {
		t.Fatalf("reason %q", s.Reason)
	}
	if _, ok := l.EngineDeadline(now); ok {
		t.Fatal("engine deadline from another boot's clock")
	}
	r, changed := l.Rebind(now)
	if !changed || r.BootID != bootB || r.BoundBoot != 30*time.Second || r.NotAfterBoot != 30*time.Second+45*time.Minute {
		t.Fatalf("rebind %+v %v", r, changed)
	}
	if again, changed := r.Rebind(now); changed || again != r {
		t.Fatal("second rebind in the same boot changed the lease")
	}
	r = persisted(t, r)
	if d, ok := r.EngineDeadline(now); !ok || d != 30*time.Second+45*time.Minute {
		t.Fatalf("engine deadline %v %v", d, ok)
	}
	// After rebinding, a later setback (to just after the receipt) cannot
	// extend it, synchronized or not.
	for _, synced := range []bool{true, false} {
		mustState(t, r, at(time.Minute, 30*time.Second+40*time.Minute, bootB, synced), Warning, 5*time.Minute)
		mustState(t, r, at(time.Minute, 30*time.Second+45*time.Minute, bootB, synced), Expired, 0)
	}
	// The original lease would have been extended by that setback: this is
	// why the boot clock must be rebound before it is relied on.
	mustState(t, l, at(time.Minute, 30*time.Second+40*time.Minute, bootB, true), Valid, 59*time.Minute)
}

func TestReceiptPlusTTLBoundsTheWallClock(t *testing.T) {
	// The panel deadline is 30 s beyond receipt + TTL (allowed skew); the
	// node's own receipt + TTL still ends the lease, also after a reboot.
	l, err := Accept(grant(ttl+MaxClockSkew), maxTTL, at(0, 1000*time.Second, bootA, true))
	if err != nil {
		t.Fatal(err)
	}
	mustState(t, l, at(ttl-10*time.Second, 5*time.Second, bootB, true), Warning, 10*time.Second)
	mustState(t, l, at(ttl, 5*time.Second, bootB, true), Expired, 0)
}

func TestRebootWithoutSynchronizedClockExpires(t *testing.T) {
	l := persisted(t, accepted(t))
	for _, now := range []Clock{
		at(15*time.Minute, 30*time.Second, bootB, false),
		at(-time.Second, 30*time.Second, bootB, true), // synchronized but behind the receipt
		at(15*time.Minute, 30*time.Second, "", true),  // boot unknown
	} {
		s := mustState(t, l, now, Expired, 0)
		if now.BootID != "" && s.Reason != "after reboot without a usable synchronized clock" {
			t.Fatalf("reason %q", s.Reason)
		}
		if r, changed := l.Rebind(now); changed || r != l {
			t.Fatalf("expired lease rebound: %+v", r)
		}
	}
	// The unusable clock may become usable: a later synchronized reading
	// still counts from the receipt.
	mustState(t, l, at(20*time.Minute, time.Minute, bootB, true), Valid, 40*time.Minute)
}

func TestExpiryOnAUsableClockAfterRebootIsPinned(t *testing.T) {
	l := persisted(t, accepted(t))
	// A usable clock after the reboot shows the deadline has passed.
	now := at(ttl, 30*time.Second, bootB, true)
	mustState(t, l, now, Expired, 0)
	r, changed := l.Rebind(now)
	if !changed || r.BootID != bootB || r.BoundBoot != 30*time.Second || r.NotAfterBoot != 30*time.Second {
		t.Fatalf("expiry not pinned to the new boot: %+v %v", r, changed)
	}
	// Setting the wall clock back afterwards revives nothing in this boot;
	// the unpinned lease would have been revived.
	setback := at(10*time.Minute, time.Minute, bootB, true)
	mustState(t, r, setback, Expired, 0)
	mustState(t, l, setback, Valid, 50*time.Minute)
	if _, ok := r.EngineDeadline(setback); ok {
		t.Fatal("engine deadline for a pinned expiry")
	}
}

func TestEngineDeadlineOnlyForAUsableLeaseOfThisBoot(t *testing.T) {
	l := accepted(t)
	if d, ok := l.EngineDeadline(at(10*time.Minute, 1000*time.Second+10*time.Minute, bootA, true)); !ok || d != 1000*time.Second+ttl {
		t.Fatalf("engine deadline %v %v", d, ok)
	}
	// The synchronized wall clock shortens the engine deadline as well.
	if d, ok := l.EngineDeadline(at(50*time.Minute, 1000*time.Second+10*time.Minute, bootA, true)); !ok || d != 1000*time.Second+20*time.Minute {
		t.Fatalf("shortened engine deadline %v %v", d, ok)
	}
	if _, ok := l.EngineDeadline(at(0, 1000*time.Second+ttl, bootA, true)); ok {
		t.Fatal("engine deadline for an expired lease")
	}
}

func TestInvalidStoredLeaseIsExpired(t *testing.T) {
	good := accepted(t)
	now := at(time.Minute, 1000*time.Second+time.Minute, bootA, true)
	mustState(t, good, now, Valid, ttl-time.Minute)
	for name, change := range map[string]func(*Lease){
		"no user":                       func(l *Lease) { l.User = "" },
		"no TTL":                        func(l *Lease) { l.TTL = 0 },
		"no boot":                       func(l *Lease) { l.BootID = "" },
		"deadline before binding":       func(l *Lease) { l.NotAfterBoot = l.BoundBoot - 1 },
		"boot deadline longer than TTL": func(l *Lease) { l.NotAfterBoot = l.BoundBoot + ttl + 1 },
		"negative binding":              func(l *Lease) { l.BoundBoot = -1 },
	} {
		t.Run(name, func(t *testing.T) {
			l := good
			change(&l)
			s := mustState(t, l, now, Expired, 0)
			if s.Reason != "invalid lease record" {
				t.Fatalf("reason %q", s.Reason)
			}
			if _, changed := l.Rebind(at(time.Minute, time.Minute, bootB, true)); changed {
				t.Fatal("invalid lease rebound")
			}
		})
	}
}
