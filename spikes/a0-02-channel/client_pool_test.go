package channel

import (
	"context"
	"errors"
	"io"
	"net"
	"net/http"
	"testing"
	"time"
)

func TestRetirePoolClosesActiveSocketWithoutChangingPublicClient(t *testing.T) {
	local, peer := net.Pipe()
	defer peer.Close()
	base := &http.Client{Transport: &http.Transport{DialContext: func(context.Context, string, string) (net.Conn, error) { return local, nil }}}
	client := &NodeClient{HTTP: base}
	first := client.controlHTTP()
	connection, err := first.Transport.(*http.Transport).DialContext(context.Background(), "tcp", "unused")
	if err != nil {
		t.Fatal(err)
	}
	defer connection.Close()
	client.retirePool()
	peer.SetReadDeadline(time.Now().Add(time.Second))
	if _, err := peer.Read(make([]byte, 1)); !errors.Is(err, io.EOF) {
		t.Fatal("active socket survived pool retirement")
	}
	if client.HTTP != base || client.controlHTTP() == first {
		t.Fatal("retirement mutated shared client or reused old pool")
	}
	client.Close()
}

func TestRetiredPoolRefusesLateDialCompletion(t *testing.T) {
	local, peer := net.Pipe()
	defer peer.Close()
	started, release := make(chan struct{}), make(chan struct{})
	base := &http.Client{Transport: &http.Transport{DialContext: func(context.Context, string, string) (net.Conn, error) { close(started); <-release; return local, nil }}}
	client := &NodeClient{HTTP: base}
	transport := client.controlHTTP().Transport.(*http.Transport)
	done := make(chan error, 1)
	go func() { _, err := transport.DialContext(context.Background(), "tcp", "unused"); done <- err }()
	<-started
	client.retirePool()
	close(release)
	if err := <-done; !errors.Is(err, net.ErrClosed) {
		t.Fatal("late connection entered retired pool")
	}
	peer.SetReadDeadline(time.Now().Add(time.Second))
	if _, err := peer.Read(make([]byte, 1)); !errors.Is(err, io.EOF) {
		t.Fatal("late connection leaked")
	}
}
