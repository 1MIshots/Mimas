package e2e

import (
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
)

type drillAccounts struct {
	operator, reader, revoked, bot string
	secrets                        []string
}

func (c client) expectDenial(method, path, session string, body any, reason string) {
	c.t.Helper()
	status, r := c.call(method, path, session, body)
	if status != 403 || r["error"] != reason {
		c.t.Fatalf("%s %s: expected 403 %s, got %d", method, path, reason, status)
	}
}

// Use the public API for both role assignment and token issuance. A
// missing second factor must not be mistaken for an RBAC denial.
func (c client) createDrillAccounts(admin string, device *phone, billing client) drillAccounts {
	t := c.t
	t.Helper()
	var a drillAccounts
	if nodes := c.must(200, "GET", "/api/v1/nodes", admin, nil)["nodes"].([]any); len(nodes) != 0 {
		t.Fatal("unexpected nodes on a fresh install")
	}
	c.expectDenial("POST", "/api/v1/audit/export", admin, nil, "confirmation_required")
	c.must(200, "POST", "/api/v1/sessions/current/confirmation", admin, map[string]string{"code": device.code(t)})
	login := func(name, role string) string {
		password := "temporary account for " + name
		c.must(201, "POST", "/api/v1/admins", admin, map[string]string{"username": name, "password": password, "role": role})
		var factor phone
		session := c.login(name, password, &factor)
		if factor.key == "" || c.must(200, "GET", "/api/v1/whoami", session, nil)["role"] != role {
			t.Fatal("role or TOTP enrollment missing")
		}
		a.secrets = append(a.secrets, password, session, factor.key)
		return session
	}
	a.operator = login("operator", "operator")
	a.reader = login("observer", "read_only")
	c.expectDenial("POST", "/api/v1/admins", a.operator, map[string]string{"username": "unexpected", "password": adminPassword, "role": "administrator"}, "forbidden")
	c.expectDenial("POST", "/api/v1/nodes", a.reader, map[string]string{"name": "unexpected"}, "forbidden")
	for _, s := range []string{a.reader, a.operator} {
		c.expectDenial("POST", "/api/v1/audit/export", s, nil, "forbidden")
		c.must(200, "GET", "/api/v1/audit", s, nil)
	}
	if len(c.must(200, "GET", "/api/v1/admins", admin, nil)["admins"].([]any)) != 3 || len(c.must(200, "GET", "/api/v1/nodes", a.reader, nil)["nodes"].([]any)) != 0 {
		t.Fatal("a forbidden write changed the installation")
	}
	const tokens = "/api/v1/api-tokens"
	temp := c.must(201, "POST", tokens, admin, map[string]any{"name": "temporary", "scopes": []string{"users:read"}, "expires_in": "24h"})
	a.revoked = temp["token"].(string)
	billing.must(200, "GET", "/api/v1/users", a.revoked, nil)
	c.must(204, "DELETE", tokens+"/"+temp["id"].(string), admin, nil)
	billing.must(401, "GET", "/api/v1/users", a.revoked, nil)
	a.bot = c.must(201, "POST", tokens, admin, map[string]any{"name": "billing", "integration": "billing", "scopes": []string{"entitlements:read", "entitlements:write"}, "expires_in": "24h"})["token"].(string)
	c.must(204, "DELETE", "/api/v1/sessions/current", a.reader, nil)
	c.must(401, "GET", "/api/v1/whoami", a.reader, nil)
	a.secrets = append(a.secrets, adminPassword, admin, device.key, a.bot, a.revoked)
	return a
}

// Only the disposable restored DB is seeded, while serve is stopped.
// 119 and 121 days distinguish the configured 120 from both the DB
// minimum (90) and the application default (365).
func seedDrillAudit(t *testing.T, appURL string) {
	t.Helper()
	conn, err := pgx.Connect(t.Context(), appURL)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close(t.Context())
	if _, err = conn.Exec(t.Context(), `INSERT INTO mimas.audit_events (occurred_at, actor_kind, action, target_id)
 VALUES (now()-interval '121 days','system','drill.retention','expired'),
        (now()-interval '119 days','system','drill.retention','keep')`); err != nil {
		t.Fatal(err)
	}
}

func (c client) checkDrillAudit(session string, factor *phone, secrets []string) {
	t := c.t
	t.Helper()
	deadline := time.Now().Add(10 * time.Second)
	events := func(action string) []any {
		return c.must(200, "GET", "/api/v1/audit?action="+action, session, nil)["events"].([]any)
	}
	purges := events("audit.purge")
	for len(purges) == 0 && time.Now().Before(deadline) {
		time.Sleep(100 * time.Millisecond)
		purges = events("audit.purge")
	}
	if len(purges) != 1 {
		t.Fatalf("expected one startup purge, got %d", len(purges))
	}
	purge := purges[0].(map[string]any)
	if purge["actor"].(map[string]any)["kind"] != "system" || purge["details"].(map[string]any)["removed"] != float64(1) {
		t.Fatal("wrong purge record")
	}
	kept := events("drill.retention")
	if len(kept) != 1 || kept[0].(map[string]any)["target_id"] != "keep" {
		t.Fatal("wrong retention cutoff")
	}
	if len(events("admin.recover")) != 1 || len(events("panel.restore")) != 1 {
		t.Fatal("lost recovery history")
	}
	c.expectDenial("POST", "/api/v1/audit/export", session, nil, "confirmation_required")
	c.must(200, "POST", "/api/v1/sessions/current/confirmation", session, map[string]string{"code": factor.code(t)})
	// This filtered NDJSON attachment must contain exactly one event.
	req, err := http.NewRequestWithContext(t.Context(), "POST", c.base+"/api/v1/audit/export?action=drill.retention", nil)
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Authorization", "Bearer "+session)
	resp, err := c.hc.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	dec := json.NewDecoder(resp.Body)
	var row map[string]any
	if resp.StatusCode != 200 || resp.Header.Get("Content-Type") != "application/x-ndjson" ||
		dec.Decode(&row) != nil || dec.Decode(new(any)) != io.EOF {
		t.Fatal("expected a single NDJSON event")
	}
	if row["action"] != "drill.retention" || row["target_id"] != "keep" || len(events("audit.export")) != 1 {
		t.Fatal("filtered export or its audit event is missing")
	}
	entries := c.must(200, "GET", "/api/v1/audit?limit=500", session, nil)
	if v := entries["next_after"]; v != nil && v != "" {
		t.Fatal("audit scan truncated")
	}
	data, err := json.Marshal(entries)
	if err != nil {
		t.Fatal(err)
	}
	checkDrillSecrets(t, string(data), secrets)
}

func checkDrillSecrets(t *testing.T, data string, secrets []string) {
	t.Helper()
	for i, secret := range secrets {
		if secret == "" || strings.Contains(data, secret) {
			t.Fatalf("missing or exposed test credential %d", i)
		}
	}
}
