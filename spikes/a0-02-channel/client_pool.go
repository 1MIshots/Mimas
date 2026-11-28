package channel

import (
	"context"
	"net"
	"net/http"
	"sync"
)

// A node owns its transport sockets. Closing only idle HTTP/2 connections is
// insufficient while the peer never acknowledges a cancelled stream reset.
type controlPool struct {
	client      *http.Client
	mu          sync.Mutex
	closed      bool
	connections map[*poolConn]bool
}
type poolConn struct {
	net.Conn
	pool     *controlPool
	once     sync.Once
	closeErr error
}

func (c *poolConn) Close() error {
	c.once.Do(func() {
		c.closeErr = c.Conn.Close()
		c.pool.mu.Lock()
		delete(c.pool.connections, c)
		c.pool.mu.Unlock()
	})
	return c.closeErr
}

func (c *NodeClient) controlHTTP() *http.Client {
	c.poolMu.Lock()
	defer c.poolMu.Unlock()
	if c.pool != nil {
		return c.pool.client
	}
	pool := &controlPool{client: c.HTTP, connections: map[*poolConn]bool{}}
	if base, ok := c.HTTP.Transport.(*http.Transport); ok {
		transport := base.Clone()
		dial := transport.DialContext
		if dial == nil {
			dial = (&net.Dialer{Timeout: c.requestTimeout()}).DialContext
		}
		transport.DialContext = func(ctx context.Context, network, address string) (net.Conn, error) {
			connection, err := dial(ctx, network, address)
			if err != nil {
				return nil, err
			}
			wrapped := &poolConn{Conn: connection, pool: pool}
			pool.mu.Lock()
			if pool.closed {
				pool.mu.Unlock()
				connection.Close()
				return nil, net.ErrClosed
			}
			pool.connections[wrapped] = true
			pool.mu.Unlock()
			return wrapped, nil
		}
		pool.client = &http.Client{Transport: transport, Timeout: c.HTTP.Timeout, Jar: c.HTTP.Jar, CheckRedirect: c.HTTP.CheckRedirect}
	}
	c.pool = pool
	return pool.client
}

func (p *controlPool) close() {
	p.mu.Lock()
	p.closed = true
	connections := make([]*poolConn, 0, len(p.connections))
	for connection := range p.connections {
		connections = append(connections, connection)
	}
	p.mu.Unlock()
	for _, connection := range connections {
		connection.Close()
	}
	p.client.CloseIdleConnections()
}
func (c *NodeClient) retirePool() {
	c.poolMu.Lock()
	old := c.pool
	c.pool = nil
	c.poolMu.Unlock()
	if old != nil {
		old.close()
	}
}

// Close releases this client's own sockets. Cancel Run before final cleanup.
func (c *NodeClient) Close() { c.retirePool(); c.HTTP.CloseIdleConnections() }
