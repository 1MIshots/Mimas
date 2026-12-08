package server

import (
	"net"
	"net/netip"
	"testing"
)

// ADR-0026 п. 5, 11 (A2 step 10в): on the direct admin listener a connection
// from an address outside admin.allowed_ips is closed right after accept,
// before TLS and before a byte of the request is read.

func allowing(t *testing.T, prefixes ...string) (*fakeListener, net.Listener, *drops) {
	t.Helper()
	var allowed []netip.Prefix
	for _, p := range prefixes {
		allowed = append(allowed, netip.MustParsePrefix(p))
	}
	inner := newFakeListener()
	d := &drops{}
	l, err := Allow(inner, allowed, d.add)
	if err != nil {
		t.Fatal(err)
	}
	return inner, l, d
}

func TestAllowClosesConnectionsFromOtherAddressesAtOnce(t *testing.T) {
	inner, l, reasons := allowing(t, "203.0.113.0/24", "2001:db8::7/128")
	a := accepting(t, l)
	stranger := from("198.51.100.9")
	inner.offer(t, stranger)
	reasons.waitFor(t, "not_allowed")
	a.none(t)
	if stranger.closes() != 1 {
		t.Fatalf("a connection from another address was not closed: %d closes", stranger.closes())
	}
	// Accepting goes on, and allowed addresses pass, an IPv4 address written
	// as IPv6 too.
	for _, ip := range []string{"203.0.113.5", "::ffff:203.0.113.200", "2001:db8::7"} {
		c := from(ip)
		inner.offer(t, c)
		if got := a.next(t); got != net.Conn(c) || c.closes() != 0 {
			t.Fatalf("%s: not handed to the server", ip)
		}
	}
	for _, ip := range []string{"203.0.114.1", "2001:db8::8", "127.0.0.1"} {
		inner.offer(t, from(ip))
	}
	reasons.waitFor(t, "not_allowed", "not_allowed", "not_allowed", "not_allowed")
	a.none(t)
}

// A connection whose address is not an IP address is refused.
func TestAllowRefusesAnUnknownAddress(t *testing.T) {
	inner, l, reasons := allowing(t, "0.0.0.0/1")
	a := accepting(t, l)
	odd := &fakeConn{addr: &net.UnixAddr{Name: "/run/odd", Net: "unix"}}
	inner.offer(t, odd)
	reasons.waitFor(t, "not_allowed")
	a.none(t)
	if odd.closes() != 1 {
		t.Fatal("a connection without an IP address was not closed")
	}
}

func TestAllowNeedsAList(t *testing.T) {
	if _, err := Allow(newFakeListener(), nil, nil); err == nil {
		t.Fatal("an empty list was accepted")
	}
	if _, err := Allow(newFakeListener(), []netip.Prefix{{}}, nil); err == nil {
		t.Fatal("an invalid prefix was accepted")
	}
}
