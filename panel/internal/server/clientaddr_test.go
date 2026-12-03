package server

import (
	"errors"
	"net/http/httptest"
	"net/netip"
	"strings"
	"testing"
)

// ADR-0026 п. 7 (A2 step 10в-2): behind Nginx the client's address comes
// from X-Forwarded-For, but only when the connection comes from a trusted
// proxy; the rightmost address that is not a trusted proxy is the client's.

func prefixes(list ...string) []netip.Prefix {
	var out []netip.Prefix
	for _, p := range list {
		out = append(out, netip.MustParsePrefix(p))
	}
	return out
}

func TestClientAddressBehindTrustedProxies(t *testing.T) {
	nginx := prefixes("127.0.0.1/32", "10.0.0.0/8")
	for _, c := range []struct {
		name      string
		peer      string
		forwarded []string
		trusted   []netip.Prefix
		want      string
	}{
		{"an untrusted peer: the header is ignored", "198.51.100.9:4000", []string{"203.0.113.5"}, nginx, "198.51.100.9"},
		{"no trusted proxies: the header is ignored", "127.0.0.1:4000", []string{"203.0.113.5"}, nil, "127.0.0.1"},
		{"one proxy", "127.0.0.1:4000", []string{"203.0.113.5"}, nginx, "203.0.113.5"},
		{"a client-supplied entry on the left", "127.0.0.1:4000", []string{"198.51.100.1, 203.0.113.5"}, nginx, "203.0.113.5"},
		{"a chain of trusted proxies", "127.0.0.1:4000", []string{"198.51.100.1, 203.0.113.5, 10.1.2.3"}, nginx, "203.0.113.5"},
		{"several headers in order", "127.0.0.1:4000", []string{"198.51.100.1", "203.0.113.5"}, nginx, "203.0.113.5"},
		{"junk left of the client", "127.0.0.1:4000", []string{"junk, 203.0.113.5"}, nginx, "203.0.113.5"},
		{"only proxies: the leftmost", "127.0.0.1:4000", []string{"10.0.0.1, 10.0.0.2"}, nginx, "10.0.0.1"},
		{"IPv6 client", "127.0.0.1:4000", []string{"2001:db8::5"}, nginx, "2001:db8::5"},
		{"an IPv4 peer written as IPv6", "[::ffff:127.0.0.1]:4000", []string{"203.0.113.5"}, nginx, "203.0.113.5"},
		{"an IPv4 client written as IPv6", "127.0.0.1:4000", []string{"::ffff:203.0.113.5"}, nginx, "203.0.113.5"},
		{"spaces", "127.0.0.1:4000", []string{" 198.51.100.1 ,203.0.113.5 "}, nginx, "203.0.113.5"},
	} {
		r := httptest.NewRequest("GET", "/api/v1/whoami", nil)
		r.RemoteAddr = c.peer
		for _, v := range c.forwarded {
			r.Header.Add("X-Forwarded-For", v)
		}
		got, err := ClientAddress(r, c.trusted)
		if err != nil || got != netip.MustParseAddr(c.want) {
			t.Errorf("%s: %v %v, want %s", c.name, got, err, c.want)
		}
	}
}

// A trusted proxy must say who the client is: a missing or broken header is
// refused rather than taken as the proxy's own address (which would put
// every client under one address).
func TestClientAddressRefusesABrokenHeaderFromAProxy(t *testing.T) {
	nginx := prefixes("127.0.0.1/32")
	many := strings.Repeat("127.0.0.1, ", MaxForwardedHops) + "127.0.0.1"
	for name, forwarded := range map[string][]string{
		"no header":                   nil,
		"an empty header":             {""},
		"only commas":                 {" , "},
		"the client entry is junk":    {"198.51.100.1, junk"},
		"an address with a port":      {"203.0.113.5:1234"},
		"an IPv6 zone":                {"fe80::1%eth0"},
		"more hops than allowed":      {many},
		"an empty entry on the right": {"203.0.113.5, "},
	} {
		r := httptest.NewRequest("GET", "/", nil)
		r.RemoteAddr = "127.0.0.1:4000"
		for _, v := range forwarded {
			r.Header.Add("X-Forwarded-For", v)
		}
		if got, err := ClientAddress(r, nginx); !errors.Is(err, ErrForwardedFor) {
			t.Errorf("%s: %v %v, want ErrForwardedFor", name, got, err)
		}
	}
	r := httptest.NewRequest("GET", "/", nil)
	r.RemoteAddr = "not an address"
	if _, err := ClientAddress(r, nginx); err == nil {
		t.Error("a request without a peer address was accepted")
	}
}
