package main

import (
	"net"
	"sync/atomic"
	"testing"
	"time"
)

func TestGateDiscardsBytesWithoutClosingSocket(t *testing.T) {
	server, peer := net.Pipe()
	defer server.Close()
	defer peer.Close()
	var cut atomic.Bool
	cut.Store(true)
	var dropped atomic.Uint64
	gate := &gatedConn{Conn: server, cut: cut.Load, dropped: &dropped}
	if n, err := gate.Write([]byte("discard")); err != nil || n != 7 {
		t.Fatal("gate closed instead of blackholing")
	}
	peer.SetReadDeadline(time.Now().Add(20 * time.Millisecond))
	buffer := make([]byte, 32)
	if _, err := peer.Read(buffer); err == nil {
		t.Fatal("blackholed bytes arrived")
	}
	peer.SetReadDeadline(time.Time{})
	cut.Store(false)
	done := make(chan error, 1)
	go func() { _, err := gate.Write([]byte("restored")); done <- err }()
	n, err := peer.Read(buffer)
	if err != nil || string(buffer[:n]) != "restored" {
		t.Fatal("same socket was not retained")
	}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if dropped.Load() != 7 {
		t.Fatal("drop counter wrong")
	}
}
