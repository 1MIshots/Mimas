package server

import (
	"errors"
	"net"
	"sync"
)

// Limits bound the connections one listener holds at the same time
// (ADR-0026 п. 12). Every held connection costs memory (a goroutine, read
// buffers, up to MaxHeaderBytes of headers), so without a bound a flood of
// connections can use up the memory of a small server (owner, 2026-12-03).
type Limits struct {
	// Total is the most connections held at once; it must be positive.
	Total int
	// PerAddress is the most connections from one client IP address; 0
	// turns this bound off. It is meaningful only where the peer address is
	// the client's: behind a proxy every connection comes from the proxy.
	PerAddress int
}

// Limit wraps inner so that a connection over the limits is closed at once,
// before the server reads a byte from it (and, on a TLS listener built on
// top, before the handshake). Accept keeps waiting for the next connection
// instead of returning an error, so the server never stops accepting
// because of a flood. dropped, if not nil, is told why a connection was
// closed: "total" or "per_address". It must not block.
func Limit(inner net.Listener, limits Limits, dropped func(reason string)) (net.Listener, error) {
	if limits.Total <= 0 {
		return nil, errors.New("connection limit: total must be positive")
	}
	if limits.PerAddress < 0 || limits.PerAddress > limits.Total {
		return nil, errors.New("connection limit: per-address bound must be between 0 and the total")
	}
	if dropped == nil {
		dropped = func(string) {}
	}
	return &limitListener{Listener: inner, limits: limits, dropped: dropped, byAddress: map[string]int{}}, nil
}

type limitListener struct {
	net.Listener
	limits    Limits
	dropped   func(reason string)
	mu        sync.Mutex
	held      int
	byAddress map[string]int // entries exist only for held connections
}

func (l *limitListener) Accept() (net.Conn, error) {
	for {
		c, err := l.Listener.Accept()
		if err != nil {
			return nil, err
		}
		address := peerAddress(c)
		if reason := l.take(address); reason != "" {
			_ = c.Close()
			l.dropped(reason)
			continue
		}
		return &limitedConn{Conn: c, release: func() { l.give(address) }}, nil
	}
}

// take reserves a place for a connection from address; it returns the
// reason when there is none.
func (l *limitListener) take(address string) string {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.held >= l.limits.Total {
		return "total"
	}
	if l.limits.PerAddress > 0 && l.byAddress[address] >= l.limits.PerAddress {
		return "per_address"
	}
	l.held++
	if l.limits.PerAddress > 0 {
		l.byAddress[address]++
	}
	return ""
}

func (l *limitListener) give(address string) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.held--
	if l.limits.PerAddress > 0 {
		if l.byAddress[address]--; l.byAddress[address] <= 0 {
			delete(l.byAddress, address)
		}
	}
}

// peerAddress is the client IP without the port; an address that is not
// TCP keeps its full string.
func peerAddress(c net.Conn) string {
	if tcp, ok := c.RemoteAddr().(*net.TCPAddr); ok {
		return tcp.IP.String()
	}
	return c.RemoteAddr().String()
}

// limitedConn frees its place once, however many times it is closed.
type limitedConn struct {
	net.Conn
	once    sync.Once
	release func()
}

func (c *limitedConn) Close() error {
	err := c.Conn.Close()
	c.once.Do(c.release)
	return err
}
