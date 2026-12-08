package e2e

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"github.com/1mishots/mimas/panel/internal/dbtest"
)

type client struct {
	t    *testing.T
	base string
	hc   *http.Client // nil: http.DefaultClient
}

func (c client) call(method, path, bearer string, body any) (int, map[string]any) {
	c.t.Helper()
	var reader io.Reader
	if body != nil {
		data, _ := json.Marshal(body)
		reader = bytes.NewReader(data)
	}
	req, err := http.NewRequest(method, c.base+path, reader)
	if err != nil {
		c.t.Fatal(err)
	}
	if bearer != "" {
		req.Header.Set("Authorization", "Bearer "+bearer)
	}
	hc := c.hc
	if hc == nil {
		hc = http.DefaultClient
	}
	resp, err := hc.Do(req)
	if err != nil {
		c.t.Fatal(err)
	}
	defer resp.Body.Close()
	var out map[string]any
	_ = json.NewDecoder(resp.Body).Decode(&out)
	return resp.StatusCode, out
}

func (c client) must(want int, method, path, bearer string, body any) map[string]any {
	c.t.Helper()
	status, out := c.call(method, path, bearer, body)
	if status != want {
		c.t.Fatalf("%s %s: status %d, want %d: %v", method, path, status, want, out)
	}
	return out
}

// Step 3 of A1 end to end with the real binary and production password
// cost: setup token file, first administrator, login, a permitted request,
// refusal after revocation (also after a restart), logout. The panel's own
// output and the setup-token command output never contain a secret.
func TestAdministratorScenarioWithTheRealBinary(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("the panel runs on Linux; SIGTERM is not available on Windows")
	}
	database := dbtest.Fresh(t)
	binary := build(t)
	listen := freePort(t)
	cfg := settings(t, database, listen)
	migrate(t, binary, cfg)

	tokenFile := filepath.Join(t.TempDir(), "setup-token")
	out, err := exec.Command(binary, "setup-token", "-config", cfg, "-out", tokenFile).CombinedOutput()
	if err != nil {
		t.Fatalf("setup-token: %v\n%s", err, out)
	}
	data, err := os.ReadFile(tokenFile)
	if err != nil {
		t.Fatal(err)
	}
	setupToken := strings.TrimSpace(string(data))
	if !strings.HasPrefix(setupToken, "mimas_setup_") || strings.Contains(string(out), setupToken) {
		t.Fatalf("setup-token output %q, file %q", out, setupToken)
	}
	if info, _ := os.Stat(tokenFile); info.Mode().Perm() != 0o600 {
		t.Fatalf("setup token file mode %v", info.Mode().Perm())
	}
	if again, err := exec.Command(binary, "setup-token", "-config", cfg, "-out", tokenFile).CombinedOutput(); err == nil {
		t.Fatalf("setup-token overwrote an existing file: %s", again)
	}

	const password = "a long administrator passphrase"
	first := start(t, binary, cfg)
	first.ready(t, listen)
	c := client{t: t, base: "http://" + listen}
	c.must(201, "POST", "/api/v1/setup", "", map[string]string{"setup_token": setupToken, "username": "admin", "password": password})
	// A1 has no separate admin listener: `listen` faces the internet and has
	// no recovery (ADR-0026 п. 9, Codex review #87).
	c.must(404, "POST", "/api/v1/recovery", "", map[string]string{"recovery_token": "mimas_recovery_x", "password": password})
	if out, err := exec.Command(binary, "setup-token", "-config", cfg, "-out", tokenFile+".2").CombinedOutput(); err == nil ||
		!strings.Contains(string(out), "already exists") {
		t.Fatalf("setup-token after setup: %v %s", err, out)
	}
	c.must(409, "POST", "/api/v1/setup", "", map[string]string{"setup_token": setupToken, "username": "other", "password": password})

	admin := &phone{}
	session := c.login("admin", password, admin)
	// ADR-0023 п.16: issuing and revoking API tokens are dangerous
	// operations; the real program asks this session for a TOTP
	// confirmation first, then allows them for five minutes.
	request := map[string]any{"name": "billing", "scopes": []string{"users:read"}, "expires_in": "720h"}
	if refused := c.must(403, "POST", "/api/v1/api-tokens", session, request); refused["error"] != "confirmation_required" || refused["correlation_id"] == "" {
		t.Fatalf("API token without a confirmation: %v", refused)
	}
	c.must(200, "POST", "/api/v1/sessions/current/confirmation", session, map[string]string{"code": admin.code(t)})
	created := c.must(201, "POST", "/api/v1/api-tokens", session, request)
	tokenID, apiToken := created["id"].(string), created["token"].(string)
	c.must(200, "GET", "/api/v1/users", apiToken, nil)
	c.must(403, "GET", "/api/v1/api-tokens", apiToken, nil)
	c.must(204, "DELETE", "/api/v1/api-tokens/"+tokenID, session, nil)
	c.must(401, "GET", "/api/v1/users", apiToken, nil)
	// Step 4: the external panel writes a right with its integration token.
	_, rights := issueToken(t, database.OwnerURL, "admin", "billing", "billing", "entitlements:read", "entitlements:write")
	right := map[string]any{"event_id": "evt-1", "version": 2, "user_handle": "alice", "state": "active", "quota_bytes": 1 << 30}
	c.must(200, "PUT", "/api/v1/entitlements/sub-1", rights, right)
	c.must(200, "PUT", "/api/v1/entitlements/sub-1", rights, right)
	c.must(204, "DELETE", "/api/v1/sessions/current", session, nil)
	c.must(401, "GET", "/api/v1/whoami", session, nil)
	first.stop(t)

	// Revocation and logout are stored, not remembered by the process.
	second := start(t, binary, cfg)
	second.ready(t, listen)
	c.must(401, "GET", "/api/v1/users", apiToken, nil)
	c.must(401, "GET", "/api/v1/whoami", session, nil)
	again := c.login("admin", password, admin)
	c.must(200, "GET", "/api/v1/whoami", again, nil)
	stored := c.must(200, "GET", "/api/v1/entitlements/sub-1", rights, nil)["entitlement"].(map[string]any)
	if stored["version"].(float64) != 2 || stored["state"] != "active" {
		t.Fatalf("right after restart: %v", stored)
	}
	c.must(409, "PUT", "/api/v1/entitlements/sub-1", rights, map[string]any{"event_id": "evt-0", "version": 1, "user_handle": "alice", "state": "active"})
	second.stop(t)

	logs := first.output.String() + second.output.String() + string(out)
	if !strings.Contains(logs, "path=/api/v1/users") || !strings.Contains(logs, "status=401") {
		t.Fatalf("access log missing:\n%s", logs)
	}
	for _, secret := range []string{password, setupToken, session, apiToken, again, rights, rights[len("mimas_api_"):], admin.key,
		setupToken[len("mimas_setup_"):], session[len("mimas_ses_"):], apiToken[len("mimas_api_"):]} {
		if strings.Contains(logs, secret) {
			t.Fatalf("panel output holds a secret:\n%s", logs)
		}
	}
	t.Logf("setup, login, permitted request, refusal after revocation and after restart: ok")
}
