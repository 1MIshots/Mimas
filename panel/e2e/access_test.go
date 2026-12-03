package e2e

import (
	"context"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"errors"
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
	"github.com/1mishots/mimas/panel/internal/testagent"
)

// Step 6 with the real binary (ADR-0020): rights written by the external
// panel reach the test agent as an Access State over the stream; a lost
// change and a restart without a journal are repaired by a snapshot; a
// revocation is denied, then confirmed by the node; the panel restarts in
// between and keeps every version.
func TestAccessStateReachesTheTestAgent(t *testing.T) {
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
	body := fmt.Sprintf(`{"listen":%q,"database_url_file":%q,"migrate_database_url_file":%q,"kek_file":%q,"authorization_lease_ttl":"1h","shutdown_timeout":"5s",
		"control":{"listen":%q,"ca_key_file":%q,"ca_cert_file":%q,"server_names":["127.0.0.1"]}}`, listen, secret, migrateSecret, filepath.Join(dir, "kek"), controlListen, keyFile, certFile)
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
	first := start(t, binary, cfg)
	first.ready(t, listen)
	c := client{t: t, base: "http://" + listen}
	const password = "a long administrator passphrase"
	c.must(201, "POST", "/api/v1/setup", "", map[string]string{"setup_token": strings.TrimSpace(string(setupToken)), "username": "admin", "password": password})
	session := c.must(201, "POST", "/api/v1/sessions", "", map[string]string{"username": "admin", "password": password})["token"].(string)
	_, rights := issueToken(t, database.OwnerURL, "admin", "billing", "billing", "entitlements:read", "entitlements:write")
	put := func(externalID, eventID string, version int, state string) {
		c.must(200, "PUT", "/api/v1/entitlements/"+externalID, rights, map[string]any{"event_id": eventID, "version": version,
			"user_handle": "user-" + externalID, "state": state})
	}
	put("alice", "e1", 1, "active")

	nodeID := c.must(201, "POST", "/api/v1/nodes", session, map[string]string{"name": "eu-1"})["id"].(string)
	enrollToken := c.must(201, "POST", "/api/v1/nodes/"+nodeID+"/enrollment-tokens", session, map[string]string{"expires_in": "1h"})["token"].(string)
	certPEM, _ := os.ReadFile(certFile)
	roots := x509.NewCertPool()
	if block, _ := pem.Decode(certPEM); block == nil || !roots.AppendCertsFromPEM(certPEM) {
		t.Fatal("CA certificate")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	defer cancel()
	agent, err := testagent.Enroll(ctx, controlListen, roots, enrollToken)
	if err != nil {
		t.Fatal(err)
	}
	if err := agent.Hello(ctx); err != nil {
		t.Fatal(err)
	}
	streamCtx, stopStream := context.WithCancel(ctx)
	streamDone := make(chan error, 1)
	go func() { _, err := agent.Stream(streamCtx, 200*time.Millisecond); streamDone <- err }()

	// waitFor waits until the agent holds exactly the rights with the given
	// external ids, at the panel's version, and the panel shows them granted
	// and confirmed by the node.
	waitFor := func(what string, want ...string) map[string]map[string]any {
		t.Helper()
		deadline := time.Now().Add(20 * time.Second)
		for {
			seq, hash, set := agent.State()
			inst := c.must(200, "GET", "/api/v1/nodes/"+nodeID+"/access", session, nil)["instances"].([]any)[0].(map[string]any)
			byExternal := map[string]map[string]any{}
			granted := 0
			for _, r := range inst["rights"].([]any) {
				right := r.(map[string]any)
				byExternal[right["external_id"].(string)] = right
				if right["state"] == "granted" {
					granted++
				}
			}
			match := len(set) == len(want) && granted == len(want) && int64(inst["seq"].(float64)) == seq &&
				inst["hash"] == hash && inst["in_sync"] == true && hash == set.Hash()
			for _, ext := range want {
				right, ok := byExternal[ext]
				if !ok || right["state"] != "granted" || right["confirmed"] != true {
					match = false
					continue
				}
				if _, ok := set[right["entitlement_id"].(string)]; !ok {
					match = false
				}
			}
			if match {
				return byExternal
			}
			if time.Now().After(deadline) {
				t.Fatalf("%s: agent seq %d hash %s, %d rights; panel %v", what, seq, hash, len(set), inst)
			}
			time.Sleep(100 * time.Millisecond)
		}
	}
	waitFor("first snapshot", "alice")
	put("bob", "e2", 1, "active")
	waitFor("a new right over the stream", "alice", "bob")

	// A change lost on the node: the hash shows it, a snapshot repairs it.
	agent.GarbleNextDelta()
	put("carol", "e3", 1, "active")
	waitFor("after a lost change", "alice", "bob", "carol")

	// Revocation: denied at once, confirmed when the node applied it.
	put("bob", "e4", 2, "revoked")
	after := waitFor("after revocation", "alice", "carol")
	if bob := after["bob"]; bob["state"] != "denied" || bob["confirmed"] != true {
		t.Fatalf("revoked right: %v", bob)
	}
	// Step 7 (ADR-0012): usage of the rights the agent serves reaches the
	// ledger; a lost acknowledgement before the panel restarts is repaired
	// by resending after it, without doubling.
	aliceID, carolID := after["alice"]["entitlement_id"].(string), after["carol"]["entitlement_id"].(string)
	if err := agent.StartEngine("run-1", []string{aliceID, carolID}); err != nil {
		t.Fatal(err)
	}
	agent.Engine.Traffic(aliceID, 1000, 20000)
	agent.Engine.Traffic(carolID, 30, 400)
	if err := agent.Collect(); err != nil {
		t.Fatal(err)
	}
	if _, err := agent.Deliver(ctx, nil); err != nil {
		t.Fatal(err)
	}
	agent.Engine.Traffic(aliceID, 5, 6)
	if err := agent.Collect(); err != nil {
		t.Fatal(err)
	}
	// Step 8 (ADR-0013/0014): leases for the rights the agent applied, at
	// the panel's epoch; the TTL comes from the settings (1h here).
	if agent.Epoch() != 1 {
		t.Fatalf("enrolled at epoch %d", agent.Epoch())
	}
	if denied, err := agent.RenewLeases(ctx); err != nil || len(denied) != 0 {
		t.Fatalf("leases: %v %v", denied, err)
	}
	for _, id := range []string{aliceID, carolID} {
		if state, left := agent.LeaseState(id); state != testagent.LeaseValid || left < 59*time.Minute || left > time.Hour {
			t.Fatalf("lease of %s: %s %v", id, state, left)
		}
	}
	for _, r := range c.must(200, "GET", "/api/v1/nodes/"+nodeID+"/access", session, nil)["instances"].([]any)[0].(map[string]any)["rights"].([]any) {
		right := r.(map[string]any)
		if right["state"] == "granted" && right["lease_expires_at"] == nil {
			t.Fatalf("no lease shown for %v", right)
		}
	}
	agent.LoseNextUsageAck()
	if _, err := agent.Deliver(ctx, nil); !errors.Is(err, testagent.ErrAckLost) {
		t.Fatalf("lost acknowledgement: %v", err)
	}
	stopStream()
	<-streamDone
	first.stop(t)

	// The panel restarts; the agent restarts without its state and gets a
	// snapshot of the same version.
	second := start(t, binary, cfg)
	second.ready(t, listen)
	if acked, err := agent.Deliver(ctx, nil); err != nil || acked != 3 || len(agent.Pending()) != 0 {
		t.Fatalf("resend after the restart: acked %d, %v, %d pending", acked, err, len(agent.Pending()))
	}
	usageOf := func(externalID string) map[string]any {
		return c.must(200, "GET", "/api/v1/entitlements/"+externalID+"/usage", rights, nil)["usage"].(map[string]any)
	}
	if u := usageOf("alice"); u["up"].(float64) != 1005 || u["down"].(float64) != 20006 || u["uncertain"] != false {
		t.Fatalf("alice's usage: %v", u)
	}
	if u := usageOf("carol"); u["up"].(float64) != 30 || u["down"].(float64) != 400 {
		t.Fatalf("carol's usage: %v", u)
	}
	// The engine dies with bytes after the last reading: carol's tail is
	// unknown, so her usage is uncertain.
	agent.Engine.Traffic(carolID, 9, 9)
	if err := agent.StartEngine("run-2", []string{aliceID, carolID}); err != nil {
		t.Fatal(err)
	}
	if _, err := agent.Deliver(ctx, nil); err != nil {
		t.Fatal(err)
	}
	if u := usageOf("carol"); u["up"].(float64) != 30 || u["uncertain"] != true {
		t.Fatalf("carol after a lost tail: %v", u)
	}
	seqBefore, hashBefore, _ := agent.State()
	agent.LoseState()
	if err := agent.Sync(ctx); err != nil {
		t.Fatal(err)
	}
	seq, hash, set := agent.State()
	if seq != seqBefore || hash != hashBefore || len(set) != 2 {
		t.Fatalf("after restarts: %d %s %v (before %d %s)", seq, hash, set, seqBefore, hashBefore)
	}
	if modes := agent.Modes(); !slices.Equal(modes[len(modes)-2:], []string{"snapshot", "current"}) {
		t.Fatalf("after a restart without state: %v", modes)
	}
	if refused := agent.Refusals(); len(refused) != 1 || refused[0] != "409 hash_mismatch" {
		t.Fatalf("refused confirmations: %v", refused)
	}
	// MIM-SEC-004 with the real binary: the log has the changes of this
	// scenario and none of its secrets.
	var events []any
	cursor := ""
	for range 100 {
		path := "/api/v1/audit?limit=500"
		if cursor != "" {
			path += "&after=" + cursor
		}
		page := c.must(200, "GET", path, session, nil)
		events = append(events, page["events"].([]any)...)
		next, _ := page["next_after"].(string)
		if next == "" {
			break
		}
		cursor = next
	}
	seen := map[string]bool{}
	for _, ev := range events {
		seen[ev.(map[string]any)["action"].(string)] = true
	}
	// The integration's token comes from the test harness (until TOTP the
	// program refuses to issue one), so there is no api_token.create here.
	for _, action := range []string{"admin.setup", "session.create", "entitlement.event", "node.create",
		"node.enrollment_token.issue", "node.enroll"} {
		if !seen[action] {
			t.Errorf("no %s in the audit log", action)
		}
	}
	raw, _ := json.Marshal(events)
	for name, secret := range map[string]string{"password": password, "setup token": strings.TrimSpace(string(setupToken)),
		"session": session, "API token": rights, "enrollment token": enrollToken} {
		if strings.Contains(string(raw), secret) {
			t.Errorf("the audit log contains the %s", name)
		}
	}
	second.stop(t)
}
