package e2e

import (
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/dbtest"
)

// closedAtOnce reports whether the panel closes a new connection to address
// without waiting for a request (the connection is over the limit).
func closedAtOnce(t *testing.T, address string) bool {
	t.Helper()
	c, err := net.DialTimeout("tcp", address, 2*time.Second)
	if err != nil {
		return true
	}
	defer c.Close()
	_ = c.SetReadDeadline(time.Now().Add(time.Second))
	_, err = c.Read(make([]byte, 1))
	if ne, ok := err.(net.Error); ok && ne.Timeout() {
		return false // held open: the server waits for the request
	}
	return err != nil
}

// hold opens n idle connections to address and returns once the panel
// holds all of them: a connection the panel closed (its place was still
// taken by a probe that is closing) is opened again.
func hold(t *testing.T, address string, n int) []net.Conn {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	conns := make([]net.Conn, 0, n)
	for {
		for len(conns) < n {
			c, err := net.DialTimeout("tcp", address, 2*time.Second)
			if err != nil {
				t.Fatal(err)
			}
			conns = append(conns, c)
		}
		time.Sleep(200 * time.Millisecond) // the panel accepts or closes them
		kept := conns[:0]
		for _, c := range conns {
			_ = c.SetReadDeadline(time.Now().Add(20 * time.Millisecond))
			_, err := c.Read(make([]byte, 1))
			if ne, ok := err.(net.Error); ok && ne.Timeout() {
				_ = c.SetReadDeadline(time.Time{})
				kept = append(kept, c)
				continue
			}
			_ = c.Close()
		}
		conns = kept
		if len(conns) == n {
			return conns
		}
		if time.Now().After(deadline) {
			t.Fatalf("the panel holds only %d of %d connections", len(conns), n)
		}
	}
}

// ADR-0026 п. 12 with the real binary: both listeners enforce their own
// connection limit from the settings, and a full `listen` does not stop
// nodes from reaching the control listener.
func TestServeLimitsConnectionsOfEachListener(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("the panel runs on Linux")
	}
	database := dbtest.Fresh(t)
	binary := build(t)
	listen, controlListen := freePort(t), freePort(t)
	dir := t.TempDir()
	secret, migrateSecret := databaseFiles(t, dir, database)
	keyFile, certFile := filepath.Join(dir, "node-ca.key"), filepath.Join(dir, "node-ca.crt")
	cfg := filepath.Join(dir, "panel.json")
	body := fmt.Sprintf(`{"listen":%q,"database_url_file":%q,"migrate_database_url_file":%q,"kek_file":%q,"recovery_public_key_file":%q,"authorization_lease_ttl":"1h","shutdown_timeout":"5s",
		"max_connections":16,
		"control":{"listen":%q,"ca_key_file":%q,"ca_cert_file":%q,"server_names":["127.0.0.1"],"max_connections":17}}`,
		listen, secret, migrateSecret, filepath.Join(dir, "kek"), recoveryKeyFile(t, dir), controlListen, keyFile, certFile)
	if err := os.WriteFile(cfg, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
	migrate(t, binary, cfg)
	if out, err := exec.Command(binary, "init-ca", "-config", cfg).CombinedOutput(); err != nil {
		t.Fatalf("init-ca: %v\n%s", err, out)
	}
	p := start(t, binary, cfg)
	p.ready(t, listen)
	// The readiness probe keeps idle keep-alive connections: they hold places.
	http.DefaultClient.CloseIdleConnections()

	held := hold(t, listen, 16)
	if !closedAtOnce(t, listen) {
		t.Fatal("listen accepted a connection over max_connections")
	}
	// The control listener has its own limit: a full listen does not close
	// its connections. (closedAtOnce closes its probe, which frees the place.)
	controlHeld := hold(t, controlListen, 16)
	if closedAtOnce(t, controlListen) {
		t.Fatal("a full listen closed connections of the control listener")
	}
	controlHeld = append(controlHeld, hold(t, controlListen, 1)...)
	if !closedAtOnce(t, controlListen) {
		t.Fatal("control accepted a connection over its max_connections")
	}
	for _, c := range append(held, controlHeld...) {
		_ = c.Close()
	}
	deadline := time.Now().Add(10 * time.Second)
	for {
		resp, err := (&http.Client{Timeout: time.Second}).Get("http://" + listen + "/healthz")
		if err == nil {
			_, _ = io.Copy(io.Discard, resp.Body)
			resp.Body.Close()
			if resp.StatusCode == http.StatusOK {
				break
			}
		}
		if time.Now().After(deadline) {
			t.Fatalf("the panel does not answer after the connections closed: %v\n%s", err, p.output)
		}
		time.Sleep(50 * time.Millisecond)
	}
	p.stop(t)
	log := p.output.String()
	for _, want := range []string{"listener=listen", "listener=control", "connections closed over the limit"} {
		if !strings.Contains(log, want) {
			t.Fatalf("the log does not report %q:\n%s", want, log)
		}
	}
}
