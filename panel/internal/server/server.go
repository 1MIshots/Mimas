// Package server runs the panel HTTP server with bounded timeouts and a
// graceful shutdown.
package server

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"sync"
	"time"
)

// New returns an HTTP server with bounded timeouts and header size; Nginx in
// front of the panel (ADR-0007) does not remove the need for these limits.
func New(handler http.Handler) *http.Server {
	return &http.Server{
		Handler:           handler,
		ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout:       30 * time.Second,
		WriteTimeout:      30 * time.Second,
		IdleTimeout:       120 * time.Second,
		MaxHeaderBytes:    64 << 10,
	}
}

// Run serves on listener until ctx ends, then shuts down: new connections
// stop at once, in-flight requests get up to shutdownTimeout to finish.
func Run(ctx context.Context, listener net.Listener, srv *http.Server, shutdownTimeout time.Duration) error {
	// net/http's Shutdown waits up to 5 s for a connection that has not sent
	// a request yet (a client pool may open one and never use it). Such a
	// connection carries nothing to finish, so it is closed once shutdown
	// begins (the listener is already closed then).
	var mu sync.Mutex
	fresh := map[net.Conn]struct{}{}
	previous := srv.ConnState
	srv.ConnState = func(c net.Conn, state http.ConnState) {
		mu.Lock()
		if state == http.StateNew {
			fresh[c] = struct{}{}
		} else {
			delete(fresh, c)
		}
		mu.Unlock()
		if previous != nil {
			previous(c, state)
		}
	}
	stopped := make(chan struct{})
	defer close(stopped)
	srv.RegisterOnShutdown(func() {
		ticker := time.NewTicker(50 * time.Millisecond)
		defer ticker.Stop()
		for {
			mu.Lock()
			for c := range fresh {
				_ = c.Close()
			}
			mu.Unlock()
			select {
			case <-stopped:
				return
			case <-ticker.C:
			}
		}
	})
	served := make(chan error, 1)
	go func() { served <- srv.Serve(listener) }()
	select {
	case err := <-served:
		return fmt.Errorf("serve: %w", err)
	case <-ctx.Done():
	}
	shutdownCtx, cancel := context.WithTimeout(context.Background(), shutdownTimeout)
	defer cancel()
	if err := srv.Shutdown(shutdownCtx); err != nil {
		_ = srv.Close()
		return fmt.Errorf("shutdown: %w", err)
	}
	if err := <-served; err != nil && !errors.Is(err, http.ErrServerClosed) {
		return fmt.Errorf("serve: %w", err)
	}
	return nil
}
