package e2e

import (
	"fmt"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"github.com/1mishots/mimas/panel/internal/dbtest"
)

// ADR-0026 п. 8–9 and scenario 8 with the real binary (A2 step 10г): the
// host writes a one-time recovery token into a new private file; through
// the tunnel it sets a new password; the old session ends, TOTP is enrolled
// again, the token does not work twice, `listen` does not serve it, the
// audit names the host, and no secret reaches the output.
func TestServeRecoversAdministratorAccessFromTheHost(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("the panel runs on Linux")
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
		"admin":{"hostname":%q,"tunnel_listen":%q,"tls_cert_file":%q,"tls_key_file":%q}}`,
		listen, secret, migrateSecret, filepath.Join(dir, "kek"), recoveryKeyFile(t, dir), adminHostname, tunnel, certFile, keyFile)
	if err := os.WriteFile(cfg, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
	migrate(t, binary, cfg)
	cert := adminCertificate(t, certFile, keyFile, 1, 0o600)
	setupFile := filepath.Join(dir, "setup-token")
	if out, err := exec.Command(binary, "setup-token", "-config", cfg, "-out", setupFile).CombinedOutput(); err != nil {
		t.Fatalf("setup-token: %v\n%s", err, out)
	}
	setupToken, err := os.ReadFile(setupFile)
	if err != nil {
		t.Fatal(err)
	}
	p := start(t, binary, cfg)
	p.ready(t, listen)
	c := client{t: t, base: "https://" + adminHostname + ":" + tunnelPort, hc: browserClient(tunnel, cert)}
	c.must(201, "POST", "/api/v1/setup", "", map[string]string{"setup_token": strings.TrimSpace(string(setupToken)), "username": "admin", "password": adminPassword})
	var first phone
	session := c.login("admin", adminPassword, &first)

	// The host: the account is required, an unknown one gets no token and
	// leaves no file.
	recoveryFile := filepath.Join(dir, "recovery-token")
	if out, err := exec.Command(binary, "recovery-token", "-config", cfg, "-out", recoveryFile).CombinedOutput(); err == nil {
		t.Fatalf("recovery-token without -account: %s", out)
	}
	if out, err := exec.Command(binary, "recovery-token", "-config", cfg, "-account", "nobody", "-out", recoveryFile).CombinedOutput(); err == nil ||
		!strings.Contains(string(out), "no active account") {
		t.Fatalf("recovery-token for an unknown account: %v %s", err, out)
	}
	if _, err := os.Stat(recoveryFile); !os.IsNotExist(err) {
		t.Fatalf("a refused recovery-token left its file: %v", err)
	}
	out, err := exec.Command(binary, "recovery-token", "-config", cfg, "-account", "admin", "-out", recoveryFile).CombinedOutput()
	if err != nil {
		t.Fatalf("recovery-token: %v\n%s", err, out)
	}
	data, err := os.ReadFile(recoveryFile)
	if err != nil {
		t.Fatal(err)
	}
	token := strings.TrimSpace(string(data))
	if !strings.HasPrefix(token, "mimas_recovery_") || strings.Contains(string(out), token) {
		t.Fatalf("recovery-token output %q, file %q", out, token)
	}
	if info, _ := os.Stat(recoveryFile); info.Mode().Perm() != 0o600 {
		t.Fatalf("recovery token file mode %v", info.Mode().Perm())
	}
	if again, err := exec.Command(binary, "recovery-token", "-config", cfg, "-account", "admin", "-out", recoveryFile).CombinedOutput(); err == nil {
		t.Fatalf("recovery-token overwrote an existing file: %s", again)
	}

	const recovered = "the recovered administrator passphrase"
	request := map[string]string{"recovery_token": token, "password": recovered}
	// `listen` faces the internet: it does not serve the recovery.
	if status, _ := (client{t: t, base: "http://" + listen}).call("POST", "/api/v1/recovery", "", request); status != 404 {
		t.Fatalf("recovery on listen: %d, want 404", status)
	}
	if reply := c.must(200, "POST", "/api/v1/recovery", "", request); reply["username"] != "admin" {
		t.Fatalf("recovery: %v", reply)
	}
	c.must(401, "GET", "/api/v1/whoami", session, nil)
	if status, reply := c.call("POST", "/api/v1/recovery", "", request); status != 401 || reply["error"] != "invalid_credentials" {
		t.Fatalf("the token used again: %d %v", status, reply)
	}
	if status, _ := c.call("POST", "/api/v1/sessions", "", map[string]string{"username": "admin", "password": adminPassword}); status != 401 {
		t.Fatalf("the old password: %d", status)
	}
	// A new TOTP key: the next login enrolls again.
	var second phone
	session = c.login("admin", recovered, &second)
	if second.key == "" || second.key == first.key {
		t.Fatal("the login after the recovery did not enroll a new TOTP key")
	}
	events := c.must(200, "GET", "/api/v1/audit?action=admin.recover", session, nil)["events"].([]any)
	if len(events) != 1 || events[0].(map[string]any)["actor"].(map[string]any)["kind"] != "host" {
		t.Fatalf("audit of the recovery: %v", events)
	}
	// 10г-2: the recovery needs attention until the Administrator marks it.
	open := c.must(200, "GET", "/api/v1/alerts", session, nil)["alerts"].([]any)
	if len(open) != 1 || open[0].(map[string]any)["code"] != "admin.recovered" || open[0].(map[string]any)["occurrences"] != 1.0 {
		t.Fatalf("needs attention after the recovery: %v", open)
	}
	c.must(204, "POST", "/api/v1/alerts/"+open[0].(map[string]any)["id"].(string)+"/acknowledge", session, map[string]int{"occurrences": 1})
	if open := c.must(200, "GET", "/api/v1/alerts", session, nil)["alerts"].([]any); len(open) != 0 {
		t.Fatalf("still needs attention after it was seen: %v", open)
	}
	p.stop(t)
	logs := p.output.String()
	if !strings.Contains(logs, "administrator access recovered from the host") {
		t.Fatalf("no record of the recovery:\n%s", logs)
	}
	if strings.Contains(logs, token) || strings.Contains(logs, recovered) {
		t.Fatal("a secret reached the log")
	}
}
