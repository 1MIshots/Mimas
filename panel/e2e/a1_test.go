package e2e

import (
	"context"
	"crypto/sha256"
	"crypto/x509"
	"encoding/hex"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/dbtest"
	"github.com/1mishots/mimas/panel/internal/epochadvance"
	"github.com/1mishots/mimas/panel/internal/leases"
	"github.com/1mishots/mimas/panel/internal/testagent"
)

// A1 step 10: one right's whole path with the real binary and the test
// agent over the real control endpoint (mTLS, HTTP/2): the external panel
// grants it, a node enrolls and applies the Access State, usage reaches the
// ledger, leases are issued with the TTL from the settings, commands run
// once (an overdue one is expired by the panel's own background job), and
// the revocation ends the lease, the final reading and the right on the
// node. The audit log holds the changes and none of the secrets. The test
// agent keeps its journals in memory: durable writes are R12.
func TestA1FromARightToItsRevocation(t *testing.T) {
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
	body := fmt.Sprintf(`{"listen":%q,"database_url_file":%q,"migrate_database_url_file":%q,"kek_file":%q,"recovery_public_key_file":%q,"authorization_lease_ttl":"45m","shutdown_timeout":"5s",
		"control":{"listen":%q,"ca_key_file":%q,"ca_cert_file":%q,"server_names":["127.0.0.1"]}}`, listen, secret, migrateSecret, filepath.Join(dir, "kek"), recoveryKeyFile(t, dir), controlListen, keyFile, certFile)
	if err := os.WriteFile(cfg, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
	migrate(t, binary, cfg)
	if out, err := exec.Command(binary, "init-ca", "-config", cfg).CombinedOutput(); err != nil {
		t.Fatalf("init-ca: %v\n%s", err, out)
	}
	tokenFile := filepath.Join(dir, "setup-token")
	if out, err := exec.Command(binary, "setup-token", "-config", cfg, "-out", tokenFile).CombinedOutput(); err != nil {
		t.Fatalf("setup-token: %v\n%s", err, out)
	}
	setupToken, _ := os.ReadFile(tokenFile)
	p := start(t, binary, cfg)
	p.ready(t, listen)
	c := client{t: t, base: "http://" + listen}
	const password = "the administrator passphrase of step ten"
	c.must(201, "POST", "/api/v1/setup", "", map[string]string{"setup_token": strings.TrimSpace(string(setupToken)), "username": "admin", "password": password})
	session := c.login("admin", password, &phone{})

	// An empty panel shows no invented nodes, commands or usage (MIM-UX-001).
	if list := c.must(200, "GET", "/api/v1/nodes", session, nil)["nodes"].([]any); len(list) != 0 {
		t.Fatalf("nodes of an empty panel: %v", list)
	}
	// Without this session's TOTP confirmation the program refuses to issue
	// API tokens (ADR-0023 п.16); the harness writes the integration's token.
	refused := c.must(403, "POST", "/api/v1/api-tokens", session, map[string]any{"name": "billing", "integration": "billing",
		"scopes": []string{"entitlements:read", "entitlements:write"}, "expires_in": "720h"})
	if refused["error"] != "confirmation_required" {
		t.Fatalf("API token without a confirmation: %v", refused)
	}
	_, rights := issueToken(t, database.OwnerURL, "admin", "billing", "billing", "entitlements:read", "entitlements:write")
	c.must(404, "GET", "/api/v1/entitlements/alice/usage", rights, nil)

	// 1. The external panel grants two rights.
	put := func(externalID, eventID string, version int, state string) {
		c.must(200, "PUT", "/api/v1/entitlements/"+externalID, rights, map[string]any{"event_id": eventID, "version": version,
			"user_handle": "user-" + externalID, "state": state})
	}
	put("alice", "a1", 1, "active")
	put("bob", "b1", 1, "active")
	usageOf := func(externalID string) map[string]any {
		return c.must(200, "GET", "/api/v1/entitlements/"+externalID+"/usage", rights, nil)["usage"].(map[string]any)
	}
	if u := usageOf("alice"); u["state"] != "no_reports" || u["up"].(float64) != 0 {
		t.Fatalf("usage before any node: %v", u)
	}

	// 2. A node enrolls with a one-time token and says hello at the panel's epoch.
	nodeID := c.must(201, "POST", "/api/v1/nodes", session, map[string]string{"name": "eu-1"})["id"].(string)
	enrollToken := c.must(201, "POST", "/api/v1/nodes/"+nodeID+"/enrollment-tokens", session, map[string]string{"expires_in": "1h"})["token"].(string)
	certPEM, _ := os.ReadFile(certFile)
	roots := x509.NewCertPool()
	if block, _ := pem.Decode(certPEM); block == nil || !roots.AppendCertsFromPEM(certPEM) {
		t.Fatal("CA certificate")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Minute)
	defer cancel()
	agent, err := testagent.Enroll(ctx, controlListen, roots, enrollToken)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := testagent.Enroll(ctx, controlListen, roots, enrollToken); err == nil {
		t.Fatal("an enrollment token was accepted twice")
	}
	// The node pinned the recovery key of the settings file and the CA
	// fingerprint as panel_id (ADR-0024 п. 4).
	recoveryText, err := os.ReadFile(filepath.Join(dir, "recovery.pub"))
	if err != nil {
		t.Fatal(err)
	}
	caBlock, _ := pem.Decode(certPEM)
	caSum := sha256.Sum256(caBlock.Bytes)
	if epochadvance.FormatPublicKey(agent.RecoveryKey())+"\n" != string(recoveryText) || agent.PanelID() != hex.EncodeToString(caSum[:]) {
		t.Fatalf("pinned recovery key %x, panel_id %s", agent.RecoveryKey(), agent.PanelID())
	}
	if err := agent.Hello(ctx); err != nil || agent.Epoch() != 1 {
		t.Fatalf("hello: epoch %d, %v", agent.Epoch(), err)
	}

	// 3. The Access State reaches the node; the panel sees it confirmed.
	if err := agent.Sync(ctx); err != nil {
		t.Fatal(err)
	}
	access := func() map[string]map[string]any {
		inst := c.must(200, "GET", "/api/v1/nodes/"+nodeID+"/access", session, nil)["instances"].([]any)[0].(map[string]any)
		out := map[string]map[string]any{}
		for _, r := range inst["rights"].([]any) {
			right := r.(map[string]any)
			out[right["external_id"].(string)] = right
		}
		if seq, hash, _ := agent.State(); int64(inst["seq"].(float64)) != seq || inst["hash"] != hash || inst["in_sync"] != true {
			t.Fatalf("panel %v, agent %d %s", inst, seq, hash)
		}
		return out
	}
	granted := access()
	for _, ext := range []string{"alice", "bob"} {
		if r := granted[ext]; r["state"] != "granted" || r["confirmed"] != true {
			t.Fatalf("%s on the node: %v", ext, r)
		}
	}
	aliceID, bobID := granted["alice"]["entitlement_id"].(string), granted["bob"]["entitlement_id"].(string)

	// 4. Usage of the rights the engine serves reaches the ledger.
	if err := agent.StartEngine("run-1", []string{aliceID, bobID}); err != nil {
		t.Fatal(err)
	}
	agent.Engine.Traffic(aliceID, 100, 2000)
	agent.Engine.Traffic(bobID, 10, 300)
	if err := agent.Collect(); err != nil {
		t.Fatal(err)
	}
	if _, err := agent.Deliver(ctx, nil); err != nil {
		t.Fatal(err)
	}
	if u := usageOf("alice"); u["state"] != "confirmed" || u["up"].(float64) != 100 || u["down"].(float64) != 2000 {
		t.Fatalf("alice's usage: %v", u)
	}

	// 5. Leases with the TTL from the settings (45 minutes).
	if denied, err := agent.RenewLeases(ctx); err != nil || len(denied) != 0 {
		t.Fatalf("leases: %v %v", denied, err)
	}
	for _, id := range []string{aliceID, bobID} {
		if state, left := agent.LeaseState(id); state != testagent.LeaseValid || left < 44*time.Minute || left > 45*time.Minute {
			t.Fatalf("lease of %s: %s %v", id, state, left)
		}
	}

	// 6. Commands run once. One that the node does not fetch before its
	// deadline is expired by the panel's background job (ADR-0021 Н2), and
	// the node's mark passes its number.
	queue := func(deadline string) map[string]any {
		return c.must(201, "POST", "/api/v1/nodes/"+nodeID+"/commands", session,
			map[string]any{"kind": "ping", "payload": map[string]int{"n": 1}, "deadline_in": deadline})
	}
	commandsOf := func() []any {
		return c.must(200, "GET", "/api/v1/nodes/"+nodeID+"/commands", session, nil)["commands"].([]any)
	}
	queue("10m")
	if refused, err := agent.PollCommands(ctx); err != nil || len(refused) != 0 || agent.CommandRuns() != 1 {
		t.Fatalf("first command: %v %v, runs %d", refused, err, agent.CommandRuns())
	}
	queue("1s")
	deadline := time.Now().Add(60 * time.Second)
	for commandsOf()[1].(map[string]any)["state"] != "expired" {
		if time.Now().After(deadline) {
			t.Fatalf("the background job did not expire the command: %v", commandsOf())
		}
		time.Sleep(500 * time.Millisecond)
	}
	queue("10m")
	if _, err := agent.PollCommands(ctx); err != nil || agent.CommandRuns() != 2 {
		t.Fatalf("command after the expired one: %v, runs %d", err, agent.CommandRuns())
	}
	if hwm, _ := agent.CommandJournal(); hwm != 3 {
		t.Fatalf("the node's mark stopped at %d", hwm)
	}
	for i, cmd := range commandsOf() {
		if want := []string{"applied", "expired", "applied"}[i]; cmd.(map[string]any)["state"] != want {
			t.Fatalf("command %d: %v", i+1, cmd)
		}
	}

	// 7. Revocation. Before the node has the new Access State, the panel
	// already refuses bob's lease; the node ends bob (final reading) and
	// serves alice on.
	put("bob", "b2", 2, "revoked")
	agent.Engine.Traffic(bobID, 5, 7)
	denied, err := agent.RenewLeases(ctx)
	if err != nil || len(denied) != 1 || denied[0].EntitlementID != bobID || denied[0].Reason != leases.DeniedRevoked {
		t.Fatalf("lease after revocation: %v %v", denied, err)
	}
	if state, _ := agent.LeaseState(bobID); state != testagent.LeaseNone {
		t.Fatalf("bob keeps a lease: %s", state)
	}
	if state, _ := agent.LeaseState(aliceID); state != testagent.LeaseValid {
		t.Fatalf("alice lost her lease: %s", state)
	}
	if ended, err := agent.ExpireLeases(); err != nil || !slices.Equal(ended, []string{bobID}) {
		t.Fatalf("rights ended: %v %v", ended, err)
	}
	agent.Engine.Traffic(aliceID, 1, 1)
	if err := agent.Collect(); err != nil {
		t.Fatal(err)
	}
	if _, err := agent.Deliver(ctx, nil); err != nil {
		t.Fatal(err)
	}
	if u := usageOf("bob"); u["up"].(float64) != 15 || u["down"].(float64) != 307 || u["uncertain"] != false {
		t.Fatalf("bob's usage up to the revocation: %v", u)
	}
	if u := usageOf("alice"); u["up"].(float64) != 101 || u["down"].(float64) != 2001 {
		t.Fatalf("alice's usage: %v", u)
	}
	// Bob is no longer read: later readings change only alice.
	agent.Engine.Traffic(aliceID, 1, 1)
	if err := agent.Collect(); err != nil {
		t.Fatal(err)
	}
	if _, err := agent.Deliver(ctx, nil); err != nil {
		t.Fatal(err)
	}
	if u := usageOf("bob"); u["up"].(float64) != 15 || u["down"].(float64) != 307 {
		t.Fatalf("bob's usage after the end: %v", u)
	}
	if err := agent.Sync(ctx); err != nil {
		t.Fatal(err)
	}
	after := access()
	if bob := after["bob"]; bob["state"] != "denied" || bob["confirmed"] != true {
		t.Fatalf("bob after the node applied the revocation: %v", bob)
	}
	if _, _, set := agent.State(); len(set) != 1 {
		t.Fatalf("the node serves %d rights", len(set))
	}

	// 8. The node's certificate is revoked: nothing it sends is accepted.
	c.must(204, "DELETE", "/api/v1/nodes/"+nodeID+"/certificate", session, nil)
	if err := agent.Sync(ctx); err == nil {
		t.Fatal("a revoked node synchronized")
	}
	if _, err := agent.RenewLeases(ctx); err == nil {
		t.Fatal("a revoked node renewed leases")
	}

	// The audit log has the scenario's changes, with the right authors, and
	// none of its secrets.
	var events []map[string]any
	cursor := ""
	for range 100 {
		path := "/api/v1/audit?limit=500"
		if cursor != "" {
			path += "&after=" + cursor
		}
		page := c.must(200, "GET", path, session, nil)
		for _, ev := range page["events"].([]any) {
			events = append(events, ev.(map[string]any))
		}
		next, _ := page["next_after"].(string)
		if next == "" {
			break
		}
		cursor = next
	}
	authors := map[string]string{}
	for _, ev := range events {
		authors[ev["action"].(string)] = ev["actor"].(map[string]any)["kind"].(string)
	}
	// The integration's token comes from the test harness (issueToken), so
	// there is no api_token.create here.
	for action, kind := range map[string]string{"setup_token.create": "system", "admin.setup": "admin", "session.create": "admin", "totp.enable": "admin",
		"entitlement.event": "api_token", "node.create": "admin", "node.enroll": "node", "command.enqueue": "admin",
		"command.finish": "node", "command.expire": "system", "node.certificate.revoke": "admin"} {
		if got, ok := authors[action]; !ok || got != kind {
			t.Errorf("%s: author %q, want %q", action, got, kind)
		}
	}
	raw, _ := json.Marshal(events)
	for name, secret := range map[string]string{"password": password, "setup token": strings.TrimSpace(string(setupToken)),
		"session": session, "API token": rights, "enrollment token": enrollToken} {
		if strings.Contains(string(raw), secret) {
			t.Errorf("the audit log contains the %s", name)
		}
	}
	p.stop(t)
}
