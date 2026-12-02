package api

import (
	"testing"

	"github.com/1mishots/mimas/panel/internal/auth"
	"github.com/1mishots/mimas/panel/internal/commands"
)

// ADR-0021 Н1: an administrator closes a command waiting for a check by
// hand, with a reason and a basis; the reply and the history say it was the
// administrator, not the node. API tokens cannot do it.
func TestAnAdministratorClosesACommandWaitingForACheck(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	session := e.login()
	id := e.expect(e.do("POST", "/api/v1/nodes", session, map[string]string{"name": "eu-1"}), 201, "create node").body["id"].(string)
	other := e.expect(e.do("POST", "/api/v1/nodes", session, map[string]string{"name": "eu-2"}), 201, "create node").body["id"].(string)
	if _, err := e.pool.Exec(testCtx(t), `UPDATE mimas.nodes SET command_kinds = ARRAY['ping']`); err != nil {
		t.Fatal(err)
	}
	queued := e.expect(e.do("POST", "/api/v1/nodes/"+id+"/commands", session,
		map[string]any{"kind": "ping", "payload": map[string]int{"n": 1}, "deadline_in": "10m"}), 201, "queue")
	cmd := queued.body["id"].(string)
	path := "/api/v1/nodes/" + id + "/commands/" + cmd + "/resolve"
	body := map[string]any{"seq": 1, "state": "failed", "reason": "the node was rebuilt", "basis": "engine config checked by hand"}
	// Not waiting for a check yet: a conflict.
	e.expect(e.do("POST", path, session, body), 409, "queued command")
	store := commands.New(e.pool)
	if _, _, err := store.Poll(testCtx(t), id); err != nil {
		t.Fatal(err)
	}
	if _, err := e.pool.Exec(testCtx(t), `UPDATE mimas.commands SET deadline = now() - interval '1 second',
		created_at = now() - interval '2 seconds' WHERE id = $1`, cmd); err != nil {
		t.Fatal(err)
	}
	if err := store.ExpireDue(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	_, token := e.apiToken(session, auth.Scopes()...)
	e.expect(e.do("POST", path, token, body), 403, "API token closes a command")
	e.expect(e.do("POST", path, session, map[string]any{"seq": 1, "state": "failed", "basis": "checked"}), 400, "no reason")
	e.expect(e.do("POST", path, session, map[string]any{"seq": 1, "state": "failed", "reason": "why"}), 400, "no basis")
	e.expect(e.do("POST", "/api/v1/nodes/"+other+"/commands/"+cmd+"/resolve", session, body), 404, "another node's command")
	r := e.expect(e.do("POST", path, session, body), 200, "close by hand")
	res, ok := r.body["resolution"].(map[string]any)
	if r.body["state"] != "failed" || !ok || res["by_kind"] != "admin" || res["reason"] != body["reason"] || res["basis"] != body["basis"] {
		t.Fatalf("closed: %s", r.raw)
	}
	list := e.expect(e.do("GET", "/api/v1/nodes/"+id+"/commands", session, nil), 200, "list").body["commands"].([]any)
	if len(list) != 1 || list[0].(map[string]any)["resolution"].(map[string]any)["by_kind"] != "admin" {
		t.Fatalf("history: %v", list)
	}
	// Another outcome afterwards is a conflict, not an overwrite.
	e.expect(e.do("POST", path, session, map[string]any{"seq": 1, "state": "applied", "reason": "x", "basis": "y"}), 409, "second outcome")
}
