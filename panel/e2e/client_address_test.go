package e2e

import (
	"context"
	"encoding/json"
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

	"github.com/1mishots/mimas/panel/internal/db"
	"github.com/1mishots/mimas/panel/internal/dbtest"
)

// integrationCall sends GET url with the token from the local address from,
// with the given X-Forwarded-For headers, and returns the status and the
// catalog code.
func integrationCall(t *testing.T, from, url, token string, forwarded ...string) (int, string) {
	t.Helper()
	dialer := &net.Dialer{LocalAddr: &net.TCPAddr{IP: net.ParseIP(from)}}
	hc := &http.Client{Timeout: 30 * time.Second, Transport: &http.Transport{DialContext: dialer.DialContext}}
	defer hc.CloseIdleConnections()
	req, err := http.NewRequest("GET", url, nil)
	if err != nil {
		t.Fatal(err)
	}
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	for _, v := range forwarded {
		req.Header.Add("X-Forwarded-For", v)
	}
	resp, err := hc.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var body map[string]any
	_ = json.NewDecoder(resp.Body).Decode(&body)
	code, _ := body["error"].(string)
	return resp.StatusCode, code
}

// ADR-0026 п. 6–7, scenario 7 with the real binary (A2 step 10в-2): behind
// a trusted proxy the client address comes from X-Forwarded-For, the bot's
// list is checked before the token, a forged header from elsewhere is
// ignored, and a proxy request without the header is refused.
func TestServeChecksTheIntegrationAddressBehindTheProxy(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("needs 127.0.0.2 on the loopback device (Linux)")
	}
	database := dbtest.Fresh(t)
	binary := build(t)
	listen, tunnel := freePort(t), freePort(t)
	_, tunnelPort, _ := net.SplitHostPort(tunnel)
	dir := t.TempDir()
	secret, migrateSecret := databaseFiles(t, dir, database)
	certFile, keyFile := filepath.Join(dir, "admin.crt"), filepath.Join(dir, "admin.key")
	cfg := filepath.Join(dir, "panel.json")
	body := fmt.Sprintf(`{"listen":%q,"database_url_file":%q,"migrate_database_url_file":%q,"kek_file":%q,"recovery_public_key_file":%q,"authorization_lease_ttl":"1h","shutdown_timeout":"5s",
		"trusted_proxies":["127.0.0.1"],"integration":{"allowed_ips":["203.0.113.0/24"]},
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
	p.ready(t, listen) // /readyz from the proxy's address without the header: health is not behind the check

	// The administrator's tunnel is not under the bot's list.
	r := adminCall(t, browserClient(tunnel, cert), "POST", "https://"+adminHostname+":"+tunnelPort+"/api/v1/setup", nil,
		map[string]string{"setup_token": strings.TrimSpace(string(setupToken)), "username": "admin", "password": adminPassword})
	if r.status != 201 {
		t.Fatalf("setup through the tunnel: %d %v", r.status, r.body)
	}
	tokenID, token := issueToken(t, database.OwnerURL, "admin", "billing", "billing", "entitlements:read")
	url := "http://" + listen + "/api/v1/entitlements"

	for _, c := range []struct {
		name      string
		from      string
		forwarded []string
		status    int
		code      string
	}{
		{"another client through the proxy", "127.0.0.1", []string{"198.51.100.1"}, 403, "address_not_allowed"},
		{"a forged entry left of another client", "127.0.0.1", []string{"203.0.113.5, 198.51.100.1"}, 403, "address_not_allowed"},
		{"the proxy without the header", "127.0.0.1", nil, 400, "forwarded_for_invalid"},
		{"a forged header from an untrusted address", "127.0.0.2", []string{"203.0.113.5"}, 403, "address_not_allowed"},
	} {
		if status, code := integrationCall(t, c.from, url, token, c.forwarded...); status != c.status || code != c.code {
			t.Errorf("%s: %d %s, want %d %s", c.name, status, code, c.status, c.code)
		}
	}
	// Refused requests never reached the token check: the token was not used.
	if used := tokenUsed(t, database.OwnerURL, tokenID); used {
		t.Fatal("a refused request reached the token check")
	}
	// The bot through the proxy: a client-supplied entry on the left is not read.
	for _, forwarded := range [][]string{{"203.0.113.5"}, {"198.51.100.1, 203.0.113.5"}} {
		if status, code := integrationCall(t, "127.0.0.1", url, token, forwarded...); status != 200 {
			t.Fatalf("the bot through the proxy %v: %d %s", forwarded, status, code)
		}
	}
	if !tokenUsed(t, database.OwnerURL, tokenID) {
		t.Fatal("the allowed request did not use the token")
	}
	p.stop(t)
	if strings.Contains(p.output.String(), "integration addresses are not restricted") {
		t.Fatalf("a warning about an unrestricted integration with a list:\n%s", p.output)
	}
}

func tokenUsed(t *testing.T, ownerURL, id string) bool {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	pool, err := db.Open(ctx, ownerURL)
	if err != nil {
		t.Fatal(err)
	}
	defer pool.Close()
	var used bool
	if err := pool.QueryRow(ctx, `SELECT last_used_at IS NOT NULL FROM mimas.api_tokens WHERE id = $1`, id).Scan(&used); err != nil {
		t.Fatal(err)
	}
	return used
}
