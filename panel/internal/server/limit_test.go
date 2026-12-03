package server

import (
	"errors"
	"fmt"
	"net"
	"sync"
	"testing"
	"time"
)

// fakeConn is a connection from a chosen address that records Close.
type fakeConn struct {
	net.Conn
	addr   net.Addr
	mu     sync.Mutex
	closed int
}

func (c *fakeConn) RemoteAddr() net.Addr { return c.addr }
func (c *fakeConn) Close() error {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.closed++
	return nil
}
func (c *fakeConn) closes() int {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.closed
}

func from(ip string) *fakeConn {
	return &fakeConn{addr: &net.TCPAddr{IP: net.ParseIP(ip), Port: 40000}}
}

// fakeListener hands out the connections sent to it, then its error.
type fakeListener struct {
	conns chan net.Conn
	err   error
}

func newFakeListener() *fakeListener { return &fakeListener{conns: make(chan net.Conn)} }

func (l *fakeListener) Accept() (net.Conn, error) {
	c, ok := <-l.conns
	if !ok {
		return nil, l.err
	}
	return c, nil
}

// offer hands c to the next Accept; a server that stopped accepting fails
// the test instead of hanging it.
func (l *fakeListener) offer(t *testing.T, c net.Conn) {
	t.Helper()
	select {
	case l.conns <- c:
	case <-time.After(2 * time.Second):
		t.Fatal("the server stopped accepting connections")
	}
}

func (l *fakeListener) Close() error   { return nil }
func (l *fakeListener) Addr() net.Addr { return &net.TCPAddr{IP: net.IPv4(127, 0, 0, 1)} }

// acceptor runs Accept in the background so a test can feed connections.
type acceptor struct {
	accepted chan net.Conn
	errs     chan error
}

func accepting(t *testing.T, l net.Listener) *acceptor {
	t.Helper()
	a := &acceptor{accepted: make(chan net.Conn, 16), errs: make(chan error, 1)}
	go func() {
		for {
			c, err := l.Accept()
			if err != nil {
				a.errs <- err
				return
			}
			a.accepted <- c
		}
	}()
	return a
}

func (a *acceptor) next(t *testing.T) net.Conn {
	t.Helper()
	select {
	case c := <-a.accepted:
		return c
	case <-time.After(2 * time.Second):
		t.Fatal("no connection was handed to the server")
		return nil
	}
}

func (a *acceptor) none(t *testing.T) {
	t.Helper()
	select {
	case c := <-a.accepted:
		t.Fatalf("a connection over the limit reached the server: %v", c.RemoteAddr())
	case <-time.After(50 * time.Millisecond):
	}
}

// drops records why connections were closed; the limit reports a drop
// after it has closed the connection.
type drops struct {
	mu      sync.Mutex
	reasons []string
}

func (d *drops) add(reason string) {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.reasons = append(d.reasons, reason)
}

// waitFor waits until exactly want were recorded.
func (d *drops) waitFor(t *testing.T, want ...string) {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for {
		d.mu.Lock()
		got := append([]string(nil), d.reasons...)
		d.mu.Unlock()
		if len(got) >= len(want) || time.Now().After(deadline) {
			if fmt.Sprint(got) != fmt.Sprint(want) {
				t.Fatalf("dropped reasons = %v, want %v", got, want)
			}
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
}

func limited(t *testing.T, limits Limits) (*fakeListener, net.Listener, *drops) {
	t.Helper()
	inner := newFakeListener()
	d := &drops{}
	l, err := Limit(inner, limits, d.add)
	if err != nil {
		t.Fatal(err)
	}
	return inner, l, d
}

func TestLimitClosesConnectionsOverTheTotalAtOnce(t *testing.T) {
	inner, l, reasons := limited(t, Limits{Total: 2})
	a := accepting(t, l)
	first, second, third := from("192.0.2.1"), from("192.0.2.2"), from("192.0.2.3")
	inner.offer(t, first)
	inner.offer(t, second)
	held := []net.Conn{a.next(t), a.next(t)}
	inner.offer(t, third)
	reasons.waitFor(t, "total")
	a.none(t)
	if third.closes() != 1 {
		t.Fatalf("the connection over the total was not closed at once: %d closes", third.closes())
	}
	// Closing a held connection frees its place.
	if err := held[0].Close(); err != nil {
		t.Fatal(err)
	}
	fourth := from("192.0.2.4")
	inner.offer(t, fourth)
	if got := a.next(t); got.RemoteAddr().String() != fourth.RemoteAddr().String() {
		t.Fatalf("accepted %v after a place was freed", got.RemoteAddr())
	}
}

func TestLimitBoundsConnectionsFromOneAddress(t *testing.T) {
	inner, l, reasons := limited(t, Limits{Total: 10, PerAddress: 1})
	a := accepting(t, l)
	one, again, other := from("192.0.2.1"), from("192.0.2.1"), from("2001:db8::1")
	inner.offer(t, one)
	held := a.next(t)
	inner.offer(t, again)
	reasons.waitFor(t, "per_address")
	a.none(t)
	if again.closes() != 1 {
		t.Fatalf("second connection from one address: %d closes", again.closes())
	}
	inner.offer(t, other)
	a.next(t)
	if err := held.Close(); err != nil {
		t.Fatal(err)
	}
	later := from("192.0.2.1")
	inner.offer(t, later)
	if got := a.next(t); got.RemoteAddr().String() != later.RemoteAddr().String() {
		t.Fatalf("accepted %v after the address freed its place", got.RemoteAddr())
	}
}

func TestLimitFreesAPlaceOnlyOnceForRepeatedClose(t *testing.T) {
	inner, l, reasons := limited(t, Limits{Total: 1})
	a := accepting(t, l)
	inner.offer(t, from("192.0.2.1"))
	held := a.next(t)
	_ = held.Close()
	_ = held.Close() // net/http and a handler may both close a connection
	inner.offer(t, from("192.0.2.2"))
	a.next(t)
	extra := from("192.0.2.3")
	inner.offer(t, extra)
	reasons.waitFor(t, "total")
	a.none(t)
	if extra.closes() != 1 {
		t.Fatal("a repeated Close freed a second place")
	}
}

func TestLimitPassesListenerErrorsThrough(t *testing.T) {
	inner, l, _ := limited(t, Limits{Total: 1})
	inner.err = net.ErrClosed
	a := accepting(t, l)
	close(inner.conns)
	select {
	case err := <-a.errs:
		if !errors.Is(err, net.ErrClosed) {
			t.Fatalf("Accept error = %v", err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("the listener error did not reach the server")
	}
}

func TestLimitRejectsUnboundedSettings(t *testing.T) {
	for _, limits := range []Limits{{Total: 0}, {Total: -1}, {Total: 4, PerAddress: -1}, {Total: 4, PerAddress: 5}} {
		if _, err := Limit(newFakeListener(), limits, nil); err == nil {
			t.Fatalf("Limit accepted %+v", limits)
		}
	}
}
