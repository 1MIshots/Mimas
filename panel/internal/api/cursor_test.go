package api

import (
	"net/url"
	"strings"
	"testing"

	"github.com/jackc/pgx/v5"

	"github.com/1mishots/mimas/panel/internal/auth"
)

// ADR-0024 п. 5: after a restore the change numbers of the copy are lower
// than those the bot has read. The bot's cursor names the restore it came
// from; a cursor of another restore, or of the old integer form, is 410
// cursor_reset, and the bot reads the rights again from the start.
func TestACursorFromBeforeARestoreIsReset(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	session := e.login()
	billing := rightsToken(e, session, "billing", auth.ScopeEntitlementsWrite, auth.ScopeEntitlementsRead)
	for _, id := range []string{"sub-1", "sub-2"} {
		body := map[string]any{"event_id": "e-" + id, "version": 1, "user_handle": "alice", "state": "active"}
		e.expect(e.do("PUT", "/api/v1/entitlements/"+id, billing, body), 200, "put")
	}
	first := e.expect(e.do("GET", "/api/v1/entitlements?limit=1", billing, nil), 200, "first page")
	cursor, _ := first.body["next_after"].(string)
	if !strings.Contains(cursor, ":") {
		t.Fatalf("the cursor is not opaque: %s", first.raw)
	}
	e.expect(e.do("GET", "/api/v1/entitlements?after="+url.QueryEscape(cursor), billing, nil), 200, "next page")

	reset := func(cursor, what string) {
		t.Helper()
		r := e.expect(e.do("GET", "/api/v1/entitlements?after="+url.QueryEscape(cursor), billing, nil), 410, what)
		entry := catalog["cursor_reset"]
		next, _ := r.body["next"].(map[string]any)
		if r.body["error"] != "cursor_reset" || entry == nil || next["ru"] != entry.NextRU {
			t.Fatalf("%s: %s", what, r.raw)
		}
	}
	reset("1", "a cursor of the old integer form")
	e.expect(e.do("GET", "/api/v1/entitlements?after=-1", billing, nil), 400, "a negative cursor")
	e.expect(e.do("GET", "/api/v1/entitlements?after=x:1", billing, nil), 400, "a malformed cursor")

	owner, err := pgx.Connect(testCtx(t), e.owner)
	if err != nil {
		t.Fatal(err)
	}
	defer owner.Close(testCtx(t))
	if _, err := owner.Exec(testCtx(t), `UPDATE mimas.installation SET restore_id = gen_random_uuid()`); err != nil {
		t.Fatal(err)
	}
	reset(cursor, "a cursor from before the restore")
	all := e.expect(e.do("GET", "/api/v1/entitlements", billing, nil), 200, "reading again from the start")
	if list, _ := all.body["entitlements"].([]any); len(list) != 2 {
		t.Fatalf("reading again: %s", all.raw)
	}
}
