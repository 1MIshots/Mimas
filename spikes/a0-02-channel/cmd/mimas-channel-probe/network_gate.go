package main

import (
	"net"
	"sync/atomic"
	"time"
)

// The gate drops raw encrypted bytes on this test listener only. It neither
// closes TCP immediately nor modifies host routes, SSH or firewall rules.
type gatedListener struct {
	net.Listener
	started            time.Time
	after, forDuration time.Duration
	dropped            atomic.Uint64
}

func (g *gatedListener) active() bool {
	elapsed := time.Since(g.started)
	return elapsed >= g.after && elapsed < g.after+g.forDuration
}
func (g *gatedListener) Accept() (net.Conn, error) {
	c, err := g.Listener.Accept()
	if err != nil {
		return nil, err
	}
	return &gatedConn{Conn: c, cut: g.active, dropped: &g.dropped}, nil
}

type gatedConn struct {
	net.Conn
	cut     func() bool
	dropped *atomic.Uint64
}

func (c *gatedConn) Read(buffer []byte) (int, error) {
	for {
		n, err := c.Conn.Read(buffer)
		if n > 0 && c.cut() {
			c.dropped.Add(uint64(n))
			if err != nil {
				return 0, err
			}
			continue
		}
		return n, err
	}
}
func (c *gatedConn) Write(buffer []byte) (int, error) {
	if c.cut() {
		c.dropped.Add(uint64(len(buffer)))
		return len(buffer), nil
	}
	return c.Conn.Write(buffer)
}
