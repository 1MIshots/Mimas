package e2e

import (
	"fmt"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"github.com/1mishots/mimas/panel/internal/dbtest"
)

// ADR-0026 scenario 9 with the real binary (A2 step 10в-3б): a flood of
// the bot's requests to `listen` gets 429 per token and per address, while
// the administrator still logs in through the tunnel.
func TestServeLimitsTheBotPerTokenAndAddress(t *testing.T) {
	database := dbtest.Fresh(t)
	binary := build(t)
	listen, tunnel := freePort(t), freePort(t)
	_, tunnelPort, _ := net.SplitHostPort(tunnel)
	dir := t.TempDir()
	secret, migrateSecret := databaseFiles(t, dir, database)
	certFile, keyFile := filepath.Join(dir, "admin.crt"), filepath.Join(dir, "admin.key")
	cfg := filepath.Join(dir, "panel.json")
	body := fmt.Sprintf(`{"listen":%q,"database_url_file":%q,"migrate_database_url_file":%q,"kek_file":%q,"recovery_public_key_file":%q,"authorization_lease_ttl":"1h","shutdown_timeout":"5s",
		"rate_limits":{"integration_token_per_minute":5,"integration_address_per_minute":8},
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
	if r := adminCall(t, browser, "POST", base+"/api/v1/setup", nil, map[string]string{
		"setup_token": strings.TrimSpace(string(setupToken)), "username": "admin", "password": adminPassword}); r.status != 201 {
		t.Fatalf("setup: %d %v", r.status, r.body)
	}
	_, first := issueToken(t, database.OwnerURL, "admin", "first", "billing", "entitlements:read")
	_, second := issueToken(t, database.OwnerURL, "admin", "second", "billing", "entitlements:read")
	url := "http://" + listen + "/api/v1/entitlements"
	expect := func(token string, status int, code, what string) {
		t.Helper()
		if got, gotCode := integrationCall(t, "127.0.0.1", url, token); got != status || gotCode != code {
			t.Fatalf("%s: %d %s, want %d %s", what, got, gotCode, status, code)
		}
	}
	// One address, 8 a minute; one token, 5 a minute.
	for i := range 5 {
		expect(first, 200, "", fmt.Sprintf("first token, request %d", i+1))
	}
	expect(first, 429, "rate_limited", "first token over its limit") // the address's 6th
	expect(second, 200, "", "second token")                          // 7th
	expect(second, 200, "", "second token again")                    // 8th
	expect(second, 429, "rate_limited", "the address over its limit")
	// The administrator is not behind the bot's limits.
	if r := adminCall(t, browser, "POST", base+"/api/v1/sessions", nil,
		map[string]string{"username": "admin", "password": adminPassword}); r.status >= 400 {
		t.Fatalf("login through the tunnel during the flood: %d %v", r.status, r.body)
	}
	p.ready(t, listen) // health is not behind the limits
	p.stop(t)
	if out := p.output.String(); !strings.Contains(out, "requests refused over the rate limit") || !strings.Contains(out, "listener=listen") {
		t.Fatalf("no record of the refusal:\n%s", out)
	}
}
