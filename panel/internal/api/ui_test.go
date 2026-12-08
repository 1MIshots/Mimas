package api

import (
	"strings"
	"testing"

	"github.com/1mishots/mimas/panel/internal/webui"
)

// The UI lives on the admin listener only (ADR-0022 п. 2, ADR-0026 п. 2):
// a GET outside /api/ gets the embedded UI under its own policy; the API
// keeps its catalogued JSON errors; other listeners have no UI at all.
func TestTheAdminListenerServesTheUI(t *testing.T) {
	admin, integration := newSplitEnv(t)
	for _, path := range []string{"/", "/login", "/nodes/123"} {
		r := admin.expect(admin.do("GET", path, "", nil), 200, "UI "+path)
		if got := r.header.Get("Content-Security-Policy"); got != webui.CSP {
			t.Fatalf("%s: policy %q", path, got)
		}
		if got := r.header.Get("Content-Type"); got != "text/html; charset=utf-8" {
			t.Fatalf("%s: type %q", path, got)
		}
		if got := r.header.Get("Strict-Transport-Security"); got == "" {
			t.Fatalf("%s: no HSTS", path)
		}
		if !strings.Contains(r.raw, "<html") {
			t.Fatalf("%s: not a page: %s", path, r.raw)
		}
	}
	// The API keeps its JSON errors and its own policy.
	r := admin.expect(admin.do("GET", "/api/v1/no-such-thing", "", nil), 404, "unknown API path")
	if r.body["error"] != "not_found" || r.header.Get("Content-Security-Policy") != "default-src 'none'; frame-ancestors 'none'" {
		t.Fatalf("unknown API path: %s %v", r.raw, r.header)
	}
	r = admin.expect(admin.do("GET", "/api", "", nil), 404, "/api")
	if r.body["error"] != "not_found" {
		t.Fatalf("/api: %s", r.raw)
	}
	// Changing methods outside the API are not the UI's.
	admin.expect(admin.do("POST", "/", "", nil), 404, "POST /")
	// The admin host check comes first: another name gets no page.
	r = admin.expect(admin.request("GET", "/", nil, map[string]string{"Host": "localhost:3000"}), 403, "UI under another host")
	if r.body["error"] != "host_not_allowed" {
		t.Fatalf("UI under another host: %s", r.raw)
	}
	// No UI on the integration listener or the single A1 listener.
	for name, e := range map[string]*env{"integration": integration, "single": newEnv(t)} {
		r := e.expect(e.do("GET", "/", "", nil), 404, "UI on "+name)
		if r.body["error"] != "not_found" {
			t.Fatalf("UI on %s: %s", name, r.raw)
		}
	}
}
