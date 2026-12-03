package api

import (
	"fmt"
	"net/http"
	"testing"

	"github.com/1mishots/mimas/panel/internal/accessstate"
	"github.com/1mishots/mimas/panel/internal/auth"
	"github.com/1mishots/mimas/panel/internal/entitlements"
	"github.com/1mishots/mimas/panel/internal/usage"
)

const billingAdminRights = "/api/v1/admin/integrations/billing/entitlements"
const partnerAdminRights = "/api/v1/admin/integrations/partner/entitlements"
const botRights = "/api/v1/entitlements"

func TestAdminReadsRightsAndUsageOfTheSelectedIntegration(t *testing.T) {
	admin, integration := newSplitEnv(t)
	admin.setUp()
	session := admin.login()
	scopes := []string{auth.ScopeEntitlementsRead, auth.ScopeEntitlementsWrite}
	billing := rightsToken(admin, session, "billing", scopes...)
	partner := rightsToken(admin, session, "partner", scopes...)

	for _, right := range []struct {
		token, id, user string
	}{
		{billing, "shared", "alice"},
		{partner, "shared", "bob"},
		{billing, "second", "carol"},
	} {
		integration.expect(integration.do("PUT", botRights+"/"+right.id, right.token, map[string]any{
			"event_id": right.id, "version": 1, "user_handle": right.user, "state": "active",
		}), http.StatusOK, "publish "+right.user)
	}

	ctx := testCtx(t)
	node, err := admin.nodes.CreateNode(ctx, "usage-node")
	if err != nil {
		t.Fatal(err)
	}
	if err := accessstate.New(admin.pool).Ensure(ctx, nil, node.ID); err != nil {
		t.Fatal(err)
	}
	rights := entitlements.New(admin.pool)
	var batches []usage.Batch
	for i, source := range []string{"billing", "partner"} {
		right, err := rights.Get(ctx, source, "shared")
		if err != nil {
			t.Fatal(err)
		}
		up := int64(11 + i)
		batches = append(batches, usage.Batch{
			Seq: int64(i + 1), CounterEpoch: 1, EngineRun: "test-run", Kind: usage.KindUsage,
			EntitlementID: right.ID, Up: up, Down: 5, CumUp: up, CumDown: 5,
		})
	}
	ledger := usage.New(admin.pool)
	if _, err := ledger.IngestCollected(ctx, nil, node.ID, batches, &usage.Collection{ID: 1, Through: 2}); err != nil {
		t.Fatal(err)
	}

	// Run through the browser session that the admin UI uses.
	browser := admin.webLogin("admin")
	read := func(path string) response {
		t.Helper()
		return admin.expect(admin.request("GET", path, nil, browser.headers(nil)), http.StatusOK, path)
	}
	for i, want := range []struct {
		path, user string
	}{
		{billingAdminRights, "alice"},
		{partnerAdminRights, "bob"},
	} {
		detail := read(want.path + "/shared")
		right, _ := detail.body["entitlement"].(map[string]any)
		if right["external_id"] != "shared" || right["user_handle"] != want.user {
			t.Fatalf("detail for %s: %s", want.path, detail.raw)
		}
		report := read(want.path + "/shared/usage")
		u, _ := report.body["usage"].(map[string]any)
		if report.body["external_id"] != "shared" || u["up"] != float64(11+i) || u["down"] != float64(5) || u["state"] != usage.StateConfirmed {
			t.Fatalf("usage for %s: %s", want.path, report.raw)
		}
	}

	first := read(billingAdminRights + "?limit=1")
	after, ok := first.body["next_after"].(float64)
	if !ok || after <= 0 {
		t.Fatalf("first page has no cursor: %s", first.raw)
	}
	second := read(fmt.Sprintf("%s?after=%.0f&limit=1", billingAdminRights, after))
	for i, page := range []response{first, second, read(partnerAdminRights)} {
		want := []string{"alice", "carol", "bob"}[i]
		items, _ := page.body["entitlements"].([]any)
		if len(items) != 1 || items[0].(map[string]any)["user_handle"] != want {
			t.Fatalf("page %d, want only %s: %s", i, want, page.raw)
		}
	}

	for _, badPage := range []string{"?limit=0", "?limit=word", "?after=-1", "?after=word"} {
		admin.expect(admin.do("GET", billingAdminRights+badPage, session, nil), http.StatusBadRequest, badPage)
	}
	admin.expect(admin.do("GET", partnerAdminRights+"/second", session, nil), http.StatusNotFound, "detail from another integration")
	admin.expect(admin.do("GET", partnerAdminRights+"/second/usage", session, nil), http.StatusNotFound, "usage from another integration")
	integration.expect(integration.do("GET", botRights+"/second", partner, nil), http.StatusNotFound, "bot is scoped to its integration")
}

func TestAdminEntitlementReadsRequireFullSessionsAndStayOnAdminListener(t *testing.T) {
	admin, integration := newSplitEnv(t)
	who := callers(t, admin)
	var session, token string
	for _, c := range who {
		if c.role == auth.RoleAdministrator {
			session = c.bearer
		}
		if c.token {
			token = c.bearer
		}
	}
	body := map[string]any{"event_id": "original", "version": 1, "user_handle": "alice", "state": "active"}
	integration.expect(integration.do("PUT", botRights+"/right", token, body), http.StatusOK, "publish the test right")
	waiting := admin.webPassword("admin")
	for _, path := range []string{billingAdminRights, billingAdminRights + "/right", billingAdminRights + "/right/usage"} {
		for _, c := range who {
			status := http.StatusUnauthorized
			if c.role != "" {
				status = http.StatusOK
			}
			admin.expect(admin.do("GET", path, c.bearer, nil), status, c.name+" "+path)
		}
		restricted := admin.expect(admin.request("GET", path, nil, waiting.headers(nil)), http.StatusForbidden, "restricted "+path)
		if restricted.body["error"] != "second_factor_required" {
			t.Fatalf("restricted session at %s: %s", path, restricted.raw)
		}
		integration.expect(integration.do("GET", path, token, nil), http.StatusNotFound, "admin route on the bot listener")
	}
	admin.expect(admin.do("GET", "/api/v1/admin/integrations/entitlements", session, nil), http.StatusNotFound, "no integration selected")
	admin.expect(admin.do("PUT", billingAdminRights+"/right", session, body), http.StatusMethodNotAllowed, "no admin write")
	admin.expect(admin.do("PUT", botRights+"/right", session, body), http.StatusNotFound, "no bot write on admin listener")
	integration.expect(integration.do("PUT", botRights+"/right", session, body), http.StatusUnauthorized, "no admin session on bot listener")
}
