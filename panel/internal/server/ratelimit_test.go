package server

import (
	"bytes"
	"log/slog"
	"net/netip"
	"strings"
	"testing"
	"time"
)

// ADR-0026 п. 12 (A2 step 10в-3): requests are counted per key (a client
// address, later a token) in a bucket that refills evenly over a minute;
// an empty bucket answers how long to wait. The number of keys is bounded,
// so a flood from many addresses cannot fill the memory.

type clock struct{ t time.Time }

func (c *clock) now() time.Time { return c.t }

func newClock() *clock { return &clock{time.Date(2026, 12, 3, 12, 0, 0, 0, time.UTC)} }

func TestRateLimitSpendsAndRefills(t *testing.T) {
	c := newClock()
	l, err := newRateLimit(3, 16, c.now)
	if err != nil {
		t.Fatal(err)
	}
	for i := range 3 {
		if wait := l.Take("a"); wait != 0 {
			t.Fatalf("request %d: wait %v", i+1, wait)
		}
	}
	// 3 a minute: one every 20 s.
	if wait := l.Take("a"); wait != 20*time.Second {
		t.Fatalf("over the limit: wait %v, want 20s", wait)
	}
	c.t = c.t.Add(10 * time.Second)
	if wait := l.Take("a"); wait != 10*time.Second {
		t.Fatalf("half refilled: wait %v, want 10s", wait)
	}
	c.t = c.t.Add(10 * time.Second)
	if wait := l.Take("a"); wait != 0 {
		t.Fatalf("refilled: wait %v", wait)
	}
	if wait := l.Take("a"); wait == 0 {
		t.Fatal("the refill gave more than one request")
	}
	// A long pause refills no more than the bucket holds.
	c.t = c.t.Add(time.Hour)
	for i := range 3 {
		if wait := l.Take("a"); wait != 0 {
			t.Fatalf("after a pause, request %d: wait %v", i+1, wait)
		}
	}
	if wait := l.Take("a"); wait == 0 {
		t.Fatal("a pause filled the bucket over its size")
	}
	// Refused requests do not spend: the wait does not grow.
	for range 5 {
		if wait := l.Take("a"); wait != 20*time.Second {
			t.Fatalf("a refused request moved the wait to %v", wait)
		}
	}
}

func TestRateLimitKeepsKeysApart(t *testing.T) {
	l, err := newRateLimit(1, 16, newClock().now)
	if err != nil {
		t.Fatal(err)
	}
	if l.Take("a") != 0 || l.Take("a") == 0 {
		t.Fatal("key a")
	}
	if l.Take("b") != 0 {
		t.Fatal("key b waits for key a")
	}
}

func TestRateLimitBoundsItsKeys(t *testing.T) {
	c := newClock()
	l, err := newRateLimit(3, 2, c.now)
	if err != nil {
		t.Fatal(err)
	}
	for range 3 {
		if wait := l.Take("first"); wait != 0 {
			t.Fatalf("known key denied: %v", wait)
		}
	}
	if wait := l.Take("second"); wait != 0 {
		t.Fatal(wait)
	}
	if wait := l.Take("new"); wait != 20*time.Second {
		t.Fatalf("full table returned %v, want the earliest full refill in 20s", wait)
	}
	if wait := l.Take("first"); wait != 20*time.Second {
		t.Fatalf("known key lost its spent budget: %v", wait)
	}
	c.t = c.t.Add(10 * time.Second)
	if wait := l.Take("new"); wait != 10*time.Second {
		t.Fatalf("partially refilled key admitted a new key: %v", wait)
	}
	c.t = c.t.Add(10 * time.Second)
	if wait := l.Take("first"); wait != 0 {
		t.Fatalf("known key denied a refilled request: %v", wait)
	}
	if wait := l.Take("new"); wait != 0 {
		t.Fatalf("a fully refilled key did not make room: %v", wait)
	}
	if _, found := l.keyed["second"]; found {
		t.Fatal("removed key is still in the lookup table")
	}
	if n := l.keys(); n != 2 {
		t.Fatalf("kept %d keys, want 2", n)
	}
}

func TestRateLimitReordersKeysAfterSpending(t *testing.T) {
	c := newClock()
	l, err := newRateLimit(3, 2, c.now)
	if err != nil {
		t.Fatal(err)
	}
	l.Take("first") // fully refills at +20s
	c.t = c.t.Add(5 * time.Second)
	l.Take("second") // +25s
	l.Take("first")  // now +40s
	c.t = c.t.Add(20 * time.Second)
	if wait := l.Take("new"); wait != 0 {
		t.Fatalf("the other key has fully refilled: %v", wait)
	}
	if _, found := l.keyed["first"]; !found {
		t.Fatal("partially spent key was removed")
	}
}
func TestRateLimitIsChecked(t *testing.T) {
	for _, perMinute := range []int{0, -1} {
		if _, err := NewRateLimit(perMinute); err == nil {
			t.Errorf("%d a minute accepted", perMinute)
		}
	}
	if _, err := NewRateLimit(1); err != nil {
		t.Fatal(err)
	}
}

// One IPv6 client usually holds a whole /64; counting each of its addresses
// apart would let it walk around the limit.
func TestAddressKey(t *testing.T) {
	for _, c := range []struct{ a, b string }{
		{"2001:db8:1:2::1", "2001:db8:1:2:ffff::9"},
		{"203.0.113.5", "203.0.113.5"},
	} {
		if AddressKey(netip.MustParseAddr(c.a)) != AddressKey(netip.MustParseAddr(c.b)) {
			t.Errorf("%s and %s have different keys", c.a, c.b)
		}
	}
	for _, c := range []struct{ a, b string }{
		{"2001:db8:1:2::1", "2001:db8:1:3::1"},
		{"203.0.113.5", "203.0.113.6"},
	} {
		if AddressKey(netip.MustParseAddr(c.a)) == AddressKey(netip.MustParseAddr(c.b)) {
			t.Errorf("%s and %s share a key", c.a, c.b)
		}
	}
}

func TestRefusalLogIsThinned(t *testing.T) {
	var out bytes.Buffer
	c := newClock()
	refused := refusalLog(slog.New(slog.NewTextHandler(&out, nil)), "admin", time.Minute, c.now)
	for range 5 {
		refused("login")
	}
	c.t = c.t.Add(time.Minute)
	refused("login")
	if n := strings.Count(out.String(), "requests refused over the rate limit"); n != 2 {
		t.Fatalf("%d records, want 2:\n%s", n, out.String())
	}
	if !strings.Contains(out.String(), "listener=admin") || !strings.Contains(out.String(), "login=5") {
		t.Fatalf("no listener or count:\n%s", out.String())
	}
}
