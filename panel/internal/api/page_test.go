package api

import (
	"encoding/json"
	"fmt"
	"net/url"
	"slices"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/accessstate"
	"github.com/1mishots/mimas/panel/internal/commands"
)

// §14.7, §2.1 (server-side pagination), Codex upstream review 2026-11-30:
// every list of the administrative API comes in pages of a bounded size in
// a stable order by a unique key; nothing is cut silently and no list
// loads a whole history.

// pages follows next_after from the first page and returns every key in
// order, failing on a repeated key or a page above limit.
func (e *env) pages(path, bearer, field, key string, limit int) []string {
	e.t.Helper()
	var keys []string
	after := ""
	for range 1000 {
		q := url.Values{"limit": {fmt.Sprint(limit)}}
		if after != "" {
			q.Set("after", after)
		}
		r := e.expect(e.do("GET", path+"?"+q.Encode(), bearer, nil), 200, path)
		items, _ := r.body[field].([]any)
		if len(items) > limit {
			e.t.Fatalf("%s: %d items in a page of %d", path, len(items), limit)
		}
		for _, item := range items {
			k := fmt.Sprint(item.(map[string]any)[key])
			if slices.Contains(keys, k) {
				e.t.Fatalf("%s: %s twice", path, k)
			}
			keys = append(keys, k)
		}
		next, _ := r.body["next_after"].(string)
		if next != "" && len(items) < limit {
			e.t.Fatalf("%s: a partial page of %d with next_after %q", path, len(items), next)
		}
		if next == "" {
			if len(items) == limit {
				e.t.Fatalf("%s: a full page without next_after", path)
			}
			return keys
		}
		after = next
	}
	e.t.Fatalf("%s: no end", path)
	return nil
}

func TestUsersComeInPagesWithoutSilentTruncation(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	session := e.login()
	if _, err := e.pool.Exec(testCtx(t), `INSERT INTO mimas.users (handle) SELECT 'u' || lpad(i::text, 4, '0') FROM generate_series(1, 1203) i`); err != nil {
		t.Fatal(err)
	}
	keys := e.pages("/api/v1/users", session, "users", "handle", 500)
	if len(keys) != 1203 || keys[0] != "u0001" || keys[1202] != "u1203" || !slices.IsSorted(keys) {
		t.Fatalf("users: %d, first %v", len(keys), keys[:3])
	}
	// The default page is bounded, and says where to go on.
	r := e.expect(e.do("GET", "/api/v1/users", session, nil), 200, "default page")
	if n := len(r.body["users"].([]any)); n != 100 || r.body["next_after"] != "u0100" {
		t.Fatalf("default page: %d users, next %v", n, r.body["next_after"])
	}
	for _, q := range []string{"limit=0", "limit=501", "limit=x", "after=Not%20A%20Handle"} {
		e.expect(e.do("GET", "/api/v1/users?"+q, session, nil), 400, q)
	}
}

func TestNodesTokensCommandsAndRightsComeInPages(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	session := e.login()
	var nodeID string
	for i := range 7 {
		r := e.expect(e.do("POST", "/api/v1/nodes", session, map[string]string{"name": fmt.Sprintf("eu-%d", i)}), 201, "create node")
		if i == 0 {
			nodeID = r.body["id"].(string)
		}
	}
	if keys := e.pages("/api/v1/nodes", session, "nodes", "name", 3); len(keys) != 7 || !slices.IsSorted(keys) {
		t.Fatalf("nodes: %v", keys)
	}
	for range 5 {
		e.apiToken(session, "users:read")
	}
	if keys := e.pages("/api/v1/api-tokens", session, "api_tokens", "id", 2); len(keys) != 5 {
		t.Fatalf("tokens: %v", keys)
	}
	e.expect(e.do("GET", "/api/v1/api-tokens?after=00000000-0000-4000-8000-000000000000", session, nil), 400, "unknown token cursor")

	cmds := commands.New(e.pool)
	if err := cmds.SetKinds(testCtx(t), nodeID, []string{commands.KindPing}); err != nil {
		t.Fatal(err)
	}
	for i := range 12 {
		if _, err := cmds.Enqueue(testCtx(t), nodeID, commands.KindPing, json.RawMessage(fmt.Sprintf(`{"n":%d}`, i)), time.Hour); err != nil {
			t.Fatal(err)
		}
	}
	keys := e.pages("/api/v1/nodes/"+nodeID+"/commands", session, "commands", "seq", 5)
	if len(keys) != 12 || keys[0] != "1" || keys[11] != "12" {
		t.Fatalf("commands: %v", keys)
	}
	e.expect(e.do("GET", "/api/v1/nodes/"+nodeID+"/commands?after=-1", session, nil), 400, "negative command cursor")

	for i := range 7 {
		if _, err := e.pool.Exec(testCtx(t), `WITH u AS (INSERT INTO mimas.users (handle) VALUES ($1) RETURNING id)
			INSERT INTO mimas.entitlements (user_id, source, version, state) SELECT id, 'local', 1, 'active' FROM u`,
			fmt.Sprintf("r%d", i)); err != nil {
			t.Fatal(err)
		}
	}
	if err := accessstate.New(e.pool).Ensure(testCtx(t), nil, nodeID); err != nil {
		t.Fatal(err)
	}
	var rights []string
	after := ""
	for {
		q := "?limit=3"
		if after != "" {
			q += "&after=" + after
		}
		r := e.expect(e.do("GET", "/api/v1/nodes/"+nodeID+"/access"+q, session, nil), 200, "access")
		inst := r.body["instances"].([]any)[0].(map[string]any)
		for _, item := range inst["rights"].([]any) {
			rights = append(rights, item.(map[string]any)["entitlement_id"].(string))
		}
		next, _ := r.body["next_after"].(string)
		if next == "" {
			break
		}
		after = next
	}
	if len(rights) != 7 || !slices.IsSorted(rights) || len(slices.Compact(slices.Clone(rights))) != 7 {
		t.Fatalf("rights: %v", rights)
	}
}

// A full queue of a node is answered 429 queue_full, not queued.
func TestAFullCommandQueueIsRefused(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	session := e.login()
	nodeID := e.expect(e.do("POST", "/api/v1/nodes", session, map[string]string{"name": "eu-1"}), 201, "create node").body["id"].(string)
	if err := commands.New(e.pool).SetKinds(testCtx(t), nodeID, []string{commands.KindPing}); err != nil {
		t.Fatal(err)
	}
	defer func(old int) { commands.MaxBacklog = old }(commands.MaxBacklog)
	commands.MaxBacklog = 2
	for range 2 {
		e.expect(e.do("POST", "/api/v1/nodes/"+nodeID+"/commands", session, map[string]any{"kind": "ping", "payload": map[string]int{"n": 1}, "deadline_in": "10m"}), 201, "queue")
	}
	r := e.expect(e.do("POST", "/api/v1/nodes/"+nodeID+"/commands", session, map[string]any{"kind": "ping", "payload": map[string]int{"n": 1}, "deadline_in": "10m"}), 429, "full queue")
	if r.body["error"] != "queue_full" || r.header.Get("Retry-After") == "" {
		t.Fatalf("full queue: %v %v", r.body, r.header)
	}
}
