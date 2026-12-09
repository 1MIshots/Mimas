package api

import (
	"fmt"
	"math/rand/v2"
	"net/url"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/auth"
)

// mockPanel stands in for the external commercial panel (§7.2, ADR-0018):
// it is the source of truth for rights, numbers versions itself and sends
// every change as an event. The network between it and Mimas is unreliable:
// events are reordered, duplicated and retried after a "lost" reply.
type mockPanel struct {
	truth  map[string]map[string]any // external id -> last event body
	events []sent
}

type sent struct {
	externalID string
	body       map[string]any
}

func newMockPanel(rng *rand.Rand, rights, changes int) *mockPanel {
	m := &mockPanel{truth: map[string]map[string]any{}}
	versions := map[string]int64{}
	base := time.Now().Add(24 * time.Hour).UTC().Truncate(time.Second)
	for i := range changes {
		id := fmt.Sprintf("sub-%d", rng.IntN(rights))
		versions[id]++
		body := map[string]any{
			"event_id":    fmt.Sprintf("evt-%d", i),
			"version":     versions[id],
			"user_handle": "user-" + strings.TrimPrefix(id, "sub-"),
			"state":       []string{"active", "suspended", "revoked"}[rng.IntN(3)],
			"valid_until": base.Add(time.Duration(rng.IntN(1000)) * time.Hour).Format(time.RFC3339),
			"quota_bytes": int64(rng.IntN(1 << 20)),
		}
		if rng.IntN(4) == 0 {
			body["valid_until"], body["quota_bytes"] = nil, nil
		}
		m.truth[id] = body
		m.events = append(m.events, sent{externalID: id, body: body})
	}
	return m
}

// deliveries returns every event one to three times, reordered within a
// window of ten, as a retrying client on a bad network would send them.
func (m *mockPanel) deliveries(rng *rand.Rand) []sent {
	var out []sent
	for _, ev := range m.events {
		for range 1 + rng.IntN(3) {
			out = append(out, ev)
		}
	}
	for i := range out {
		j := min(len(out)-1, i+rng.IntN(10))
		out[i], out[j] = out[j], out[i]
	}
	return out
}

func rightsToken(e *env, session, integration string, scopes ...string) string {
	e.t.Helper()
	r := e.expect(e.do("POST", "/api/v1/api-tokens", session, map[string]any{"name": integration, "scopes": scopes,
		"expires_in": "24h", "integration": integration}), 201, "create rights token")
	return r.body["token"].(string)
}

// reconcile pages through the change list as the external panel would.
func reconcile(e *env, token string, limit int) map[string]map[string]any {
	e.t.Helper()
	got := map[string]map[string]any{}
	after := ""
	for {
		r := e.expect(e.do("GET", fmt.Sprintf("/api/v1/entitlements?after=%s&limit=%d", url.QueryEscape(after), limit), token, nil), 200, "list")
		list := r.body["entitlements"].([]any)
		for _, item := range list {
			ent := item.(map[string]any)
			got[ent["external_id"].(string)] = ent
		}
		next := r.body["next_after"].(string)
		if len(list) == 0 {
			if after != "" && next != after {
				e.t.Fatalf("empty page moved the cursor from %v to %v", after, next)
			}
			return got
		}
		after = next
	}
}

func TestMockPanelContractDuplicatesReorderingAndRetriesNeverWidenAccess(t *testing.T) {
	for seed := range 3 {
		e := newEnv(t)
		e.setUp()
		session := e.login()
		token := rightsToken(e, session, "billing", auth.ScopeEntitlementsRead, auth.ScopeEntitlementsWrite)
		rng := rand.New(rand.NewPCG(uint64(seed), 2026))
		panel := newMockPanel(rng, 6, 120)
		queue := make(chan sent)
		var wg sync.WaitGroup
		var mu sync.Mutex
		statuses := map[int]int{}
		for range 6 {
			wg.Add(1)
			go func() {
				defer wg.Done()
				for ev := range queue {
					r := e.do("PUT", "/api/v1/entitlements/"+ev.externalID, token, ev.body)
					mu.Lock()
					statuses[r.status]++
					mu.Unlock()
					sentVersion := float64(ev.body["version"].(int64))
					event, _ := r.body["event"].(map[string]any)
					current, _ := r.body["current"].(map[string]any)
					if event == nil || current == nil || event["event_id"] != ev.body["event_id"] || event["version"] != sentVersion {
						t.Errorf("seed %d: reply without the event and the current right: %s", seed, r.raw)
						continue
					}
					switch r.status {
					case 200:
						// Applied, now or on first delivery; the right is at least this version.
						if event["outcome"] != "applied" || current["version"].(float64) < sentVersion {
							t.Errorf("seed %d: 200 for %s v%v: %s", seed, ev.externalID, sentVersion, r.raw)
						}
					case 409:
						// Only an older version may be refused, and the right is already newer.
						if r.body["error"] != "stale_version" || event["outcome"] != "stale" || current["version"].(float64) <= sentVersion {
							t.Errorf("seed %d: unexpected 409 for %s v%v: %s", seed, ev.externalID, sentVersion, r.raw)
						}
					default:
						t.Errorf("seed %d: %s v%d: status %d: %s", seed, ev.externalID, ev.body["version"], r.status, r.raw)
					}
				}
			}()
		}
		deliveries := panel.deliveries(rng)
		for _, ev := range deliveries {
			queue <- ev
		}
		close(queue)
		wg.Wait()

		got := reconcile(e, token, 4)
		if len(got) != len(panel.truth) {
			t.Fatalf("seed %d: Mimas has %d rights, the panel %d", seed, len(got), len(panel.truth))
		}
		for id, want := range panel.truth {
			have := got[id]
			if have["version"].(float64) != float64(want["version"].(int64)) || have["state"] != want["state"] ||
				fmt.Sprint(have["user_handle"]) != want["user_handle"] {
				t.Fatalf("seed %d: %s: Mimas %v, panel %v", seed, id, have, want)
			}
			if want["valid_until"] == nil && have["valid_until"] != nil || want["valid_until"] != nil && have["valid_until"] == nil {
				t.Fatalf("seed %d: %s validity: Mimas %v, panel %v", seed, id, have["valid_until"], want["valid_until"])
			}
			if want["valid_until"] != nil {
				wantUntil, _ := time.Parse(time.RFC3339, want["valid_until"].(string))
				haveUntil, _ := time.Parse(time.RFC3339Nano, have["valid_until"].(string))
				if !wantUntil.Equal(haveUntil) {
					t.Fatalf("seed %d: %s validity: Mimas %v, panel %v", seed, id, haveUntil, wantUntil)
				}
			}
		}
		t.Logf("seed %d: %d events, %d deliveries, statuses %v; reconciled %d rights", seed, len(panel.events), len(deliveries), statuses, len(got))
	}
}

func TestStaleReactivationOfARevokedRightIsRefused(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	session := e.login()
	token := rightsToken(e, session, "billing", auth.ScopeEntitlementsRead, auth.ScopeEntitlementsWrite)
	put := func(id string, version int, state string, until any) response {
		return e.do("PUT", "/api/v1/entitlements/sub-1", token, map[string]any{"event_id": id, "version": version,
			"user_handle": "alice", "state": state, "valid_until": until})
	}
	e.expect(put("e1", 1, "active", "2027-01-01T00:00:00Z"), 200, "create")
	e.expect(put("e3", 3, "revoked", nil), 200, "revoke")
	r := e.expect(put("e2", 2, "active", "2099-01-01T00:00:00Z"), 409, "late reactivation")
	event, current := r.body["event"].(map[string]any), r.body["current"].(map[string]any)
	if r.body["error"] != "stale_version" || event["outcome"] != "stale" || event["replay"] != false || current["version"].(float64) != 3 {
		t.Fatalf("stale reply: %s", r.raw)
	}
	// A replay answers the stored outcome of the event and, separately, the
	// right as it is now: e1 was applied, the right has since been revoked.
	r = e.expect(put("e1", 1, "active", "2027-01-01T00:00:00Z"), 200, "replayed creation")
	if r.header.Get("Idempotent-Replay") != "true" {
		t.Fatal("replay not marked")
	}
	event, current = r.body["event"].(map[string]any), r.body["current"].(map[string]any)
	if event["outcome"] != "applied" || event["replay"] != true || event["version"].(float64) != 1 {
		t.Fatalf("replay lost the stored outcome: %s", r.raw)
	}
	if current["state"] != "revoked" || current["effective"] != "revoked" || current["version"].(float64) != 3 {
		t.Fatalf("replay re-opened the right: %s", r.raw)
	}
	// The replay of a refused event is refused the same way.
	r = e.expect(put("e2", 2, "active", "2099-01-01T00:00:00Z"), 409, "replayed late reactivation")
	if event := r.body["event"].(map[string]any); event["outcome"] != "stale" || event["replay"] != true || r.header.Get("Idempotent-Replay") != "true" {
		t.Fatalf("replayed stale reply: %s", r.raw)
	}
	r = e.expect(put("e1", 1, "active", "2099-01-01T00:00:00Z"), 409, "event id reused with a longer validity")
	if r.body["error"] != "event_id_reused" {
		t.Fatalf("reuse reply: %s", r.raw)
	}
	r = e.expect(e.do("GET", "/api/v1/entitlements/sub-1", token, nil), 200, "read")
	if ent := r.body["entitlement"].(map[string]any); ent["state"] != "revoked" || ent["version"].(float64) != 3 {
		t.Fatalf("right after stale events: %s", r.raw)
	}
}

func TestOnlyTheIntegrationTokenReachesItsRights(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	session := e.login()
	billing := rightsToken(e, session, "billing", auth.ScopeEntitlementsRead, auth.ScopeEntitlementsWrite)
	crm := rightsToken(e, session, "crm", auth.ScopeEntitlementsRead, auth.ScopeEntitlementsWrite)
	readOnly := rightsToken(e, session, "billing", auth.ScopeEntitlementsRead)
	_, usersOnly := e.apiToken(session, auth.ScopeUsersRead)
	body := map[string]any{"event_id": "e1", "version": 1, "user_handle": "alice", "state": "active"}
	e.expect(e.do("PUT", "/api/v1/entitlements/sub-1", billing, body), 200, "own integration")
	e.expect(e.do("GET", "/api/v1/entitlements/sub-1", crm, nil), 404, "another integration reads")
	e.expect(e.do("GET", "/api/v1/entitlements/sub-1", readOnly, nil), 200, "read-only token reads")
	e.expect(e.do("PUT", "/api/v1/entitlements/sub-1", readOnly, body), 403, "read-only token writes")
	e.expect(e.do("PUT", "/api/v1/entitlements/sub-1", session, body), 403, "administrator session writes an integration right")
	e.expect(e.do("GET", "/api/v1/entitlements", usersOnly, nil), 403, "users:read token lists rights")
	r := e.expect(e.do("GET", "/api/v1/entitlements", crm, nil), 200, "crm list")
	if len(r.body["entitlements"].([]any)) != 0 {
		t.Fatalf("crm sees billing rights: %s", r.raw)
	}
	e.expect(e.do("PUT", "/api/v1/entitlements/sub-1", billing, map[string]any{"event_id": "e2", "version": 1.5, "user_handle": "alice", "state": "active"}), 400, "fractional version")
	e.expect(e.do("PUT", "/api/v1/entitlements/sub-1", billing, map[string]any{"event_id": "e3", "version": 2, "user_handle": "alice", "state": "active", "extra": 1}), 400, "unknown field")
	e.expect(e.do("PUT", "/api/v1/entitlements/a%2Fb", billing, body), 400, "external id with a slash")
	e.expect(e.do("GET", "/api/v1/entitlements?limit=1000", billing, nil), 400, "limit too large")
	e.expect(e.do("GET", "/api/v1/entitlements?after=-1", billing, nil), 400, "negative cursor")
	e.expect(e.do("POST", "/api/v1/api-tokens", session, map[string]any{"name": "x", "scopes": []string{"entitlements:write"}, "expires_in": "1h"}), 400, "rights token without integration")
}
