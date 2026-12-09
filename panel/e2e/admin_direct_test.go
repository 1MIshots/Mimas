package e2e

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"fmt"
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

// browserFrom is browserClient whose connections come from the local
// address from (Linux routes all of 127.0.0.0/8 to the loopback device).
func browserFrom(from, address string, trusted ...*x509.Certificate) *http.Client {
	roots := x509.NewCertPool()
	for _, c := range trusted {
		roots.AddCert(c)
	}
	dialer := &net.Dialer{LocalAddr: &net.TCPAddr{IP: net.ParseIP(from)}}
	transport := &http.Transport{
		TLSClientConfig: &tls.Config{RootCAs: roots},
		DialContext: func(ctx context.Context, network, _ string) (net.Conn, error) {
			return dialer.DialContext(ctx, network, address)
		},
		ForceAttemptHTTP2: true,
	}
	return &http.Client{Transport: transport, Timeout: 30 * time.Second}
}

// closedBeforeTLS reports whether the panel closes a connection from the
// local address from without answering a TLS ClientHello.
func closedBeforeTLS(t *testing.T, from, address string) bool {
	t.Helper()
	dialer := &net.Dialer{LocalAddr: &net.TCPAddr{IP: net.ParseIP(from)}, Timeout: 2 * time.Second}
	c, err := dialer.Dial("tcp", address)
	if err != nil {
		return true
	}
	defer c.Close()
	conn := tls.Client(c, &tls.Config{ServerName: adminHostname, InsecureSkipVerify: true}) // only whether TLS starts
	_ = conn.SetDeadline(time.Now().Add(3 * time.Second))
	err = conn.Handshake()
	if ne, ok := err.(net.Error); ok && ne.Timeout() {
		t.Fatal("the panel held a refused connection open")
	}
	return err != nil
}

// ADR-0026 п. 1, 5, 11 and scenario 4 with the real binary (A2 step 10в):
// the direct admin way admits only admin.allowed_ips, closes other
// addresses before TLS, serves the admin routes under its own Host and
// Origin, and a session works on both ways.
func TestServeDirectAdminWayAdmitsOnlyItsAddresses(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("needs 127.0.0.2 on the loopback device (Linux)")
	}
	database := dbtest.Fresh(t)
	binary := build(t)
	listen, tunnel, direct := freePort(t), freePort(t), freePort(t)
	_, tunnelPort, _ := net.SplitHostPort(tunnel)
	_, directPort, _ := net.SplitHostPort(direct)
	tunnelOrigin := "https://" + adminHostname + ":" + tunnelPort
	directOrigin := "https://" + adminHostname + ":" + directPort
	dir := t.TempDir()
	secret, migrateSecret := databaseFiles(t, dir, database)
	certFile, keyFile := filepath.Join(dir, "admin.crt"), filepath.Join(dir, "admin.key")
	cfg := filepath.Join(dir, "panel.json")
	body := fmt.Sprintf(`{"listen":%q,"database_url_file":%q,"migrate_database_url_file":%q,"kek_file":%q,"recovery_public_key_file":%q,"authorization_lease_ttl":"1h","shutdown_timeout":"5s",
		"admin":{"hostname":%q,"tunnel_listen":%q,"tls_cert_file":%q,"tls_key_file":%q,
			"https_listen":%q,"allowed_ips":["127.0.0.2"],"max_connections":16,"max_connections_per_address":4}}`,
		listen, secret, migrateSecret, filepath.Join(dir, "kek"), recoveryKeyFile(t, dir), adminHostname, tunnel, certFile, keyFile, direct)
	if err := os.WriteFile(cfg, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
	migrate(t, binary, cfg)
	cert := adminCertificate(t, certFile, keyFile, 1, 0o600)
	tokenFile := filepath.Join(dir, "setup-token")
	if out, err := exec.Command(binary, "setup-token", "-config", cfg, "-out", tokenFile).CombinedOutput(); err != nil {
		t.Fatalf("setup-token: %v\n%s", err, out)
	}
	setupToken, err := os.ReadFile(tokenFile)
	if err != nil {
		t.Fatal(err)
	}
	p := start(t, binary, cfg)
	p.ready(t, listen)

	// Another address: closed before TLS, setup and login included.
	if !closedBeforeTLS(t, "127.0.0.1", direct) {
		t.Fatal("a connection from an address outside allowed_ips got a TLS handshake")
	}
	stranger := browserFrom("127.0.0.1", direct, cert)
	if _, err := stranger.Post(directOrigin+"/api/v1/setup", "application/json", strings.NewReader(`{}`)); err == nil {
		t.Fatal("a request from an address outside allowed_ips was answered")
	}

	// The allowed address: setup and login over the direct way.
	allowed := browserFrom("127.0.0.2", direct, cert)
	r := adminCall(t, allowed, "POST", directOrigin+"/api/v1/setup", nil,
		map[string]string{"setup_token": strings.TrimSpace(string(setupToken)), "username": "admin", "password": adminPassword})
	if r.status != 201 || r.header.Get("Strict-Transport-Security") == "" {
		t.Fatalf("setup on the direct way: %d %v %v", r.status, r.body, r.header)
	}
	session := client{t: t, base: directOrigin, hc: allowed}.login("admin", adminPassword, &phone{})
	// Each way takes only its own Host: the tunnel's address is refused here.
	r = adminCall(t, allowed, "GET", directOrigin+"/api/v1/whoami",
		map[string]string{"Host": adminHostname + ":" + tunnelPort, "Authorization": "Bearer " + session}, nil)
	if r.status != 403 || r.body["error"] != "host_not_allowed" {
		t.Fatalf("the tunnel's Host on the direct way: %d %v", r.status, r.body)
	}
	// A browser login on the direct way checks its own Origin.
	r = adminCall(t, allowed, "POST", directOrigin+"/api/v1/sessions", map[string]string{"Origin": tunnelOrigin},
		map[string]any{"username": "admin", "password": adminPassword, "web": true})
	if r.status != 403 {
		t.Fatalf("a browser login with the tunnel's Origin on the direct way: %d %v", r.status, r.body)
	}
	// One server: the session of the direct way works through the tunnel.
	tunnelClient := browserClient(tunnel, cert)
	if r := adminCall(t, tunnelClient, "GET", tunnelOrigin+"/api/v1/whoami", map[string]string{"Authorization": "Bearer " + session}, nil); r.status != 200 {
		t.Fatalf("the session through the tunnel: %d %v", r.status, r.body)
	}

	// The direct way bounds one address (4 here); the tunnel has no such
	// bound (every tunnel connection comes from 127.0.0.1).
	allowed.CloseIdleConnections()
	tunnelClient.CloseIdleConnections()
	var held []net.Conn
	dialer := &net.Dialer{LocalAddr: &net.TCPAddr{IP: net.ParseIP("127.0.0.2")}}
	for range 4 {
		c, err := dialer.Dial("tcp", direct)
		if err != nil {
			t.Fatal(err)
		}
		held = append(held, c)
	}
	time.Sleep(200 * time.Millisecond)
	if !closedBeforeTLS(t, "127.0.0.2", direct) {
		t.Fatal("the direct way accepted a fifth connection from one address")
	}
	tunnelHeld := hold(t, tunnel, 8)
	for _, c := range append(held, tunnelHeld...) {
		_ = c.Close()
	}

	p.stop(t)
	log := p.output.String()
	// One drop record a minute: the first drop (not_allowed) is written, the
	// per-address one within the same minute only counted.
	for _, want := range []string{"admin https listener", "listener=admin_https", "not_allowed"} {
		if !strings.Contains(log, want) {
			t.Fatalf("the log has no %q:\n%s", want, log)
		}
	}
}
