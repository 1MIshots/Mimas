package api

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/json"
	"net/url"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/commands"
	"github.com/1mishots/mimas/panel/internal/nodes"
	"github.com/1mishots/mimas/panel/internal/pki"
)

// MIM-SEC-004 through the API: every administrative change of the step 3–9
// scenario is in the audit log with its actor, in order, and no secret —
// password, setup, session, API or enrollment token, command payload — is in
// it. Only an administrator session reads the log.

func (e *env) auditAll(session string) []map[string]any {
	e.t.Helper()
	var out []map[string]any
	after := ""
	for range 100 {
		q := url.Values{"limit": {"7"}}
		if after != "" {
			q.Set("after", after)
		}
		r := e.expect(e.do("GET", "/api/v1/audit?"+q.Encode(), session, nil), 200, "audit")
		for _, item := range r.body["events"].([]any) {
			out = append(out, item.(map[string]any))
		}
		next, _ := r.body["next_after"].(string)
		if next == "" {
			return out
		}
		after = next
	}
	e.t.Fatal("audit pages did not end")
	return nil
}

func TestEveryChangeIsAuditedWithoutSecrets(t *testing.T) {
	e := newEnv(t)
	setupToken, err := e.svc.CreateSetupToken(testCtx(t), time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	e.expect(e.do("POST", "/api/v1/setup", "", map[string]string{"setup_token": setupToken, "username": "admin", "password": password}), 201, "setup")
	e.expect(e.do("POST", "/api/v1/sessions", "", map[string]string{"username": "admin", "password": "a wrong passphrase of length"}), 401, "failed login")
	session := e.login()
	tokenID, apiToken := e.apiToken(session, "entitlements:read", "entitlements:write")
	e.expect(e.do("PUT", "/api/v1/entitlements/sub-1", apiToken, map[string]any{"event_id": "e1", "version": 1, "user_handle": "alice", "state": "active"}), 200, "right")
	e.expect(e.do("PUT", "/api/v1/entitlements/sub-1", apiToken, map[string]any{"event_id": "e1", "version": 1, "user_handle": "alice", "state": "active"}), 200, "replay")
	nodeID := e.expect(e.do("POST", "/api/v1/nodes", session, map[string]string{"name": "eu-1"}), 201, "node").body["id"].(string)
	enroll := e.expect(e.do("POST", "/api/v1/nodes/"+nodeID+"/enrollment-tokens", session, map[string]string{"expires_in": "1h"}), 201, "enrollment token")
	enrollToken := enroll.body["token"].(string)
	ca, err := pki.Generate(time.Now())
	if err != nil {
		t.Fatal(err)
	}
	key, _ := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	csr, _ := x509.CreateCertificateRequest(rand.Reader, &x509.CertificateRequest{Subject: pkix.Name{CommonName: "n"}}, key)
	// The API env's node store has its own CA; enrollment uses it directly.
	if _, err := nodes.New(e.pool, ca).Enroll(testCtx(t), enrollToken, csr); err != nil {
		t.Fatal(err)
	}
	if err := commands.New(e.pool).SetKinds(testCtx(t), nodeID, []string{commands.KindPing}); err != nil {
		t.Fatal(err)
	}
	const marker = "payload-marker-7f3a"
	e.expect(e.do("POST", "/api/v1/nodes/"+nodeID+"/commands", session, map[string]any{"kind": "ping", "payload": map[string]string{"note": marker}, "deadline_in": "10m"}), 201, "command")
	e.expect(e.do("DELETE", "/api/v1/nodes/"+nodeID+"/certificate", session, nil), 204, "revoke certificate")
	e.expect(e.do("DELETE", "/api/v1/api-tokens/"+tokenID, session, nil), 204, "revoke API token")

	// Only an administrator session reads the log.
	other := e.login()
	_, reader := e.apiToken(other, "users:read")
	e.expect(e.do("GET", "/api/v1/audit", reader, nil), 403, "API token reads the log")
	e.expect(e.do("GET", "/api/v1/audit", "", nil), 401, "anonymous reads the log")
	e.expect(e.do("GET", "/api/v1/audit?limit=0", other, nil), 400, "bad page")

	events := e.auditAll(other)
	// The test environment opens the key ring first, as serve does at its
	// start (the login counters need it, ADR-0028); its creation record is
	// not an action of this API.
	if len(events) == 0 || events[0]["action"] != "keyring.init" {
		t.Fatal("the key ring's creation is not the first record")
	}
	events = events[1:]
	var actions []string
	for _, ev := range events {
		actions = append(actions, ev["action"].(string))
	}
	// The first login enables TOTP (ADR-0023 В3-а); a later one passes the
	// second factor: two sessions each, the restricted one and the full one.
	want := []string{"setup_token.create", "admin.setup", "login.failed", "session.create", "totp.enrollment.start", "totp.enable",
		"session.create", "api_token.create", "entitlement.event",
		"node.create", "node.enrollment_token.issue", "node.enroll", "command.enqueue", "node.certificate.revoke", "api_token.revoke",
		"session.create", "session.create", "api_token.create"}
	if !slices.Equal(actions, want) {
		t.Fatalf("audited actions\n got %v\nwant %v", actions, want)
	}
	actorOf := func(i int) map[string]any { return events[i]["actor"].(map[string]any) }
	if a := actorOf(0); a["kind"] != "system" {
		t.Errorf("setup token by the command line: %v", a)
	}
	if a := actorOf(2); a["kind"] != "anonymous" {
		t.Errorf("failed login: %v", a)
	}
	for _, i := range []int{4, 5, 6} {
		if a := actorOf(i); a["kind"] != "admin" || a["id"] != "admin" {
			t.Errorf("%s by the administrator: %v", events[i]["action"], a)
		}
	}
	if a := actorOf(8); a["kind"] != "api_token" || a["id"] != tokenID {
		t.Errorf("right written by the integration: %v", a)
	}
	if a := actorOf(9); a["kind"] != "admin" || a["id"] != "admin" {
		t.Errorf("node created by the administrator: %v", a)
	}
	if a := actorOf(11); a["kind"] != "node" || a["id"] != nodeID {
		t.Errorf("enrollment by the node: %v", a)
	}
	if ev := events[8]; ev["outcome"] != "applied" || ev["target_kind"] != "entitlement" {
		t.Errorf("right event: %v", ev)
	}
	raw, _ := json.Marshal(events)
	totpKey, _ := e.keys.Load("admin")
	for name, secret := range map[string]string{"TOTP key": totpKey.(string), "password": password, "setup token": setupToken, "session": session,
		"API token": apiToken, "enrollment token": enrollToken, "command payload": marker, "wrong password": "a wrong passphrase of length"} {
		if strings.Contains(string(raw), secret) {
			t.Errorf("the audit log contains the %s", name)
		}
	}
}
