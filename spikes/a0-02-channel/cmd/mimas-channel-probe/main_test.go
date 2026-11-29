package main

import (
	"context"
	"net"
	"sync"
	"testing"
	"time"
)

func TestProbeSurvivesTCPDropWithDurableJournalAndPollingFallback(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	server, boot, err := startPanel(listener, t.TempDir())
	if err != nil {
		listener.Close()
		t.Fatal(err)
	}
	defer server.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	result, err := runNode(ctx, "https://"+listener.Addr().String(), boot, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	if !result.HTTP2 || !result.JournalSurvived || !result.Polling || result.TCPDrops != 1 || result.Applied != 60 || result.Executions != 60 || result.Unique != 60 || result.Heartbeats < 2 || !result.HeartbeatState || !result.TimeReliable {
		t.Fatalf("transport lost safety or delivery: %+v", result)
	}
}

func TestProbeUsesConfiguredTLSName(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	server, boot, err := startNamedPanel(listener, t.TempDir(), "control.example.net")
	if err != nil {
		listener.Close()
		t.Fatal(err)
	}
	defer server.Close()
	if boot.ServerName != "control.example.net" {
		t.Fatal("requested TLS name was not included in bootstrap")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	if _, err := runNode(ctx, "https://"+listener.Addr().String(), boot, t.TempDir()); err != nil {
		t.Fatal(err)
	}
}

type observedListener struct {
	net.Listener
	mu      sync.Mutex
	sources []string
}

func (l *observedListener) Accept() (net.Conn, error) {
	connection, err := l.Listener.Accept()
	if err == nil {
		host, _, splitErr := net.SplitHostPort(connection.RemoteAddr().String())
		if splitErr != nil {
			connection.Close()
			return nil, splitErr
		}
		l.mu.Lock()
		l.sources = append(l.sources, host)
		l.mu.Unlock()
	}
	return connection, err
}

func TestProbeCanBindSourceAddress(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	observed := &observedListener{Listener: listener}
	server, boot, err := startPanel(observed, t.TempDir())
	if err != nil {
		listener.Close()
		t.Fatal(err)
	}
	defer server.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	// A distinct loopback source proves the choice reaches every actual socket,
	// including enrollment, control, reconnect after ACK loss, and polling.
	const source = "127.0.0.2"
	result, err := runBoundNode(ctx, "https://"+listener.Addr().String(), boot, t.TempDir(), net.ParseIP(source))
	if err != nil {
		t.Fatal(err)
	}
	if result.Applied != 60 || result.Unique != 60 {
		t.Fatal("source binding changed delivery or idempotence")
	}
	observed.mu.Lock()
	defer observed.mu.Unlock()
	if len(observed.sources) < 2 {
		t.Fatal("enrollment and control connections were not both observed")
	}
	for _, actual := range observed.sources {
		if actual != source {
			t.Fatalf("outgoing socket ignored source binding: %s", actual)
		}
	}
}
