package e2e

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"testing"

	"github.com/1mishots/mimas/panel/internal/dbtest"
)

// ADR-0026 п. 12, scenario 9 with the real binary (A2 step 10в-3а): login
// attempts from one address over rate_limits.login_per_minute get 429 with
// Retry-After before the password is checked, the refusals are logged
// thinly, and the other listener is not touched.
func TestServeLimitsLoginAttemptsPerAddress(t *testing.T) {
	database := dbtest.Fresh(t)
	binary := build(t)
	listen, tunnel := freePort(t), freePort(t)
	_, tunnelPort, _ := net.SplitHostPort(tunnel)
	dir := t.TempDir()
	secret, migrateSecret := databaseFiles(t, dir, database)
	certFile, keyFile := filepath.Join(dir, "admin.crt"), filepath.Join(dir, "admin.key")
	cfg := filepath.Join(dir, "panel.json")
	body := fmt.Sprintf(`{"listen":%q,"database_url_file":%q,"migrate_database_url_file":%q,"kek_file":%q,"recovery_public_key_file":%q,"authorization_lease_ttl":"1h","shutdown_timeout":"5s",
		"rate_limits":{"login_per_minute":3},
		"admin":{"hostname":%q,"tunnel_listen":%q,"tls_cert_file":%q,"tls_key_file":%q}}`,
		listen, secret, migrateSecret, filepath.Join(dir, "kek"), recoveryKeyFile(t, dir), adminHostname, tunnel, certFile, keyFile)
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

	browser := browserClient(tunnel, cert)
	base := "https://" + adminHostname + ":" + tunnelPort
	// The first attempt: setup.
	if r := adminCall(t, browser, "POST", base+"/api/v1/setup", nil, map[string]string{
		"setup_token": strings.TrimSpace(string(setupToken)), "username": "admin", "password": adminPassword}); r.status != 201 {
		t.Fatalf("setup: %d %v", r.status, r.body)
	}
	login := func(password string) adminReply {
		return adminCall(t, browser, "POST", base+"/api/v1/sessions", nil, map[string]string{"username": "admin", "password": password})
	}
	for range 2 {
		if r := login("wrong password"); r.status != 401 {
			t.Fatalf("a wrong password: %d %v", r.status, r.body)
		}
	}
	// The fourth attempt in the minute, with the right password: refused
	// before the password is checked.
	r := login(adminPassword)
	if r.status != 429 || r.body["error"] != "rate_limited" {
		t.Fatalf("over the limit: %d %v", r.status, r.body)
	}
	if seconds, err := strconv.Atoi(r.header.Get("Retry-After")); err != nil || seconds < 1 || seconds > 20 {
		t.Fatalf("Retry-After %q", r.header.Get("Retry-After"))
	}
	// `listen` has its own limits: health still answers there.
	p.ready(t, listen)
	p.stop(t)
	out := p.output.String()
	if !strings.Contains(out, "requests refused over the rate limit") || !strings.Contains(out, "listener=admin") {
		t.Fatalf("no record of the refusal:\n%s", out)
	}
	if strings.Contains(out, adminPassword) || strings.Contains(out, "wrong password") {
		t.Fatal("a password reached the log")
	}
}

// Without an admin block (A1) login is on `listen`, and the same limit
// applies there.
func TestServeLimitsLoginAttemptsOnTheSingleListener(t *testing.T) {
	database := dbtest.Fresh(t)
	binary := build(t)
	listen := freePort(t)
	dir := t.TempDir()
	secret, migrateSecret := databaseFiles(t, dir, database)
	cfg := filepath.Join(dir, "panel.json")
	body := fmt.Sprintf(`{"listen":%q,"database_url_file":%q,"migrate_database_url_file":%q,"kek_file":%q,"recovery_public_key_file":%q,"authorization_lease_ttl":"1h","shutdown_timeout":"5s",
		"rate_limits":{"login_per_minute":2}}`, listen, secret, migrateSecret, filepath.Join(dir, "kek"), recoveryKeyFile(t, dir))
	if err := os.WriteFile(cfg, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
	migrate(t, binary, cfg)
	p := start(t, binary, cfg)
	p.ready(t, listen)
	login := func() int {
		data, _ := json.Marshal(map[string]string{"username": "nobody", "password": "wrong password"})
		resp, err := http.Post("http://"+listen+"/api/v1/sessions", "application/json", bytes.NewReader(data))
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		return resp.StatusCode
	}
	for range 2 {
		if status := login(); status != 401 {
			t.Fatalf("a wrong login: %d", status)
		}
	}
	if status := login(); status != 429 {
		t.Fatalf("over the limit: %d, want 429", status)
	}
	p.stop(t)
	if !strings.Contains(p.output.String(), "listener=listen") {
		t.Fatalf("no record of the refusal on listen:\n%s", p.output)
	}
}
