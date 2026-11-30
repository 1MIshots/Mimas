package control

import (
	"context"
	"crypto/tls"
	"io"
	"net"
	"net/http"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/pki"
	"github.com/1mishots/mimas/panel/internal/server"
)

// Codex review of PR #24 (2026-11-29): the real serve path (TLSConfig ->
// tls.NewListener -> server.Run) answered HTTP/1.1 with an empty ALPN,
// although ADR-0007 makes HTTP/2 the main transport.
func TestControlEndpointNegotiatesHTTP2OnTheRealServePath(t *testing.T) {
	ca, err := pki.Generate(time.Now())
	if err != nil {
		t.Fatal(err)
	}
	cfg, err := TLSConfig(ca, []string{"127.0.0.1"})
	if err != nil {
		t.Fatal(err)
	}
	plain, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	listener := tls.NewListener(plain, cfg)
	srv := server.New(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.Write([]byte("ok")) }))
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- server.Run(ctx, listener, srv, time.Second) }()
	defer func() {
		cancel()
		if err := <-done; err != nil {
			t.Error(err)
		}
	}()
	tr := &http.Transport{ForceAttemptHTTP2: true, TLSClientConfig: &tls.Config{RootCAs: ca.Pool(), MinVersion: tls.VersionTLS13}}
	defer tr.CloseIdleConnections()
	client := &http.Client{Transport: tr, Timeout: 5 * time.Second}
	response, err := client.Get("https://" + listener.Addr().String() + "/")
	if err != nil {
		t.Fatal(err)
	}
	io.Copy(io.Discard, response.Body)
	response.Body.Close()
	if response.ProtoMajor != 2 {
		t.Fatalf("control endpoint negotiated %s, ALPN=%q; ADR-0007 specifies HTTP/2", response.Proto, response.TLS.NegotiatedProtocol)
	}
}
