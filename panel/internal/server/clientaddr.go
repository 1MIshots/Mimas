package server

import (
	"errors"
	"net/http"
	"net/netip"
	"strings"
)

// MaxForwardedHops bounds the X-Forwarded-For entries walked from the right:
// a chain of trusted proxies is short, and a long header must not cost work.
const MaxForwardedHops = 16

// ErrForwardedFor: a request from a trusted proxy without a usable
// X-Forwarded-For. It is refused rather than taken as the proxy's own
// address, which would put every client under one address.
var ErrForwardedFor = errors.New("a request from a trusted proxy needs a valid X-Forwarded-For")

// ClientAddress returns the address of the client of r (ADR-0026 п. 7).
// A connection from outside trusted is the client itself, and its
// X-Forwarded-For is ignored (anyone can send one). From a trusted proxy the
// header is read from the right: proxies append the address they saw, so
// the rightmost entry that is not a trusted proxy is the client; entries
// further left were sent by the client and are never read. Nginx must set
// the header with $proxy_add_x_forwarded_for or overwrite it with
// $remote_addr, never pass on what the client sent as the only value.
func ClientAddress(r *http.Request, trusted []netip.Prefix) (netip.Addr, error) {
	peer, err := netip.ParseAddrPort(r.RemoteAddr)
	if err != nil {
		return netip.Addr{}, errors.New("the request has no peer address")
	}
	address := peer.Addr().Unmap()
	if !contains(trusted, address) {
		return address, nil
	}
	// Walk the header values and their entries from the right, without
	// splitting or copying what lies left of the client (issue #74).
	values := r.Header.Values("X-Forwarded-For")
	hops := 0
	for i := len(values) - 1; i >= 0; i-- {
		rest := values[i]
		for more := true; more; {
			entry := rest
			comma := strings.LastIndexByte(rest, ',')
			if more = comma >= 0; more {
				entry, rest = rest[comma+1:], rest[:comma]
			}
			if hops == MaxForwardedHops {
				return netip.Addr{}, ErrForwardedFor
			}
			hops++
			ip, err := netip.ParseAddr(strings.TrimSpace(entry))
			if err != nil || ip.Zone() != "" {
				return netip.Addr{}, ErrForwardedFor
			}
			if address = ip.Unmap(); !contains(trusted, address) {
				return address, nil
			}
		}
	}
	// No header, or only trusted proxies in it: nobody says who the client
	// is (issue #73).
	return netip.Addr{}, ErrForwardedFor
}

func contains(prefixes []netip.Prefix, ip netip.Addr) bool {
	for _, p := range prefixes {
		if p.Contains(ip) {
			return true
		}
	}
	return false
}
