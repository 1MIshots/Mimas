package server

import (
	"errors"
	"net"
	"net/netip"
)

// Allow wraps inner so that a connection from an address outside allowed is
// closed right after accept: before TLS, before a byte of the request is
// read, before the connection limit counts it (ADR-0026 п. 5, 11). A flood
// from other addresses then costs the panel no handshakes. The address is
// taken from the connection itself: there is no proxy in front of the
// direct admin listener. Accept keeps waiting for the next connection;
// dropped, if not nil, is told "not_allowed" and must not block.
func Allow(inner net.Listener, allowed []netip.Prefix, dropped func(reason string)) (net.Listener, error) {
	if len(allowed) == 0 {
		return nil, errors.New("address list: at least one address is required")
	}
	for _, p := range allowed {
		if !p.IsValid() {
			return nil, errors.New("address list: invalid prefix")
		}
	}
	if dropped == nil {
		dropped = func(string) {}
	}
	return &allowListener{Listener: inner, allowed: allowed, dropped: dropped}, nil
}

type allowListener struct {
	net.Listener
	allowed []netip.Prefix
	dropped func(reason string)
}

func (l *allowListener) Accept() (net.Conn, error) {
	for {
		c, err := l.Listener.Accept()
		if err != nil {
			return nil, err
		}
		if l.admits(c.RemoteAddr()) {
			return c, nil
		}
		_ = c.Close()
		l.dropped("not_allowed")
	}
}

func (l *allowListener) admits(addr net.Addr) bool {
	tcp, ok := addr.(*net.TCPAddr)
	if !ok {
		return false
	}
	ip, ok := netip.AddrFromSlice(tcp.IP)
	if !ok {
		return false
	}
	ip = ip.Unmap()
	for _, p := range l.allowed {
		if p.Contains(ip) {
			return true
		}
	}
	return false
}
