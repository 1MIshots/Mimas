package api

import (
	"context"
	"go/ast"
	"go/parser"
	"go/token"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"
)

// A2 step 3 (ADR-0023 п.4): accounts and roles. Every change is audited
// without the password; a role change or disabling revokes every session of
// the account at once; the last active administrator is never disabled or
// demoted, also by two parallel requests.

func TestAccountsAreCreatedChangedAndDisabledWithTheirSessions(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	admin := e.login()
	r := e.expect(e.do("POST", "/api/v1/admins", admin, map[string]string{"username": "olga", "password": password, "role": "operator"}), 201, "create")
	id := r.body["id"].(string)
	e.expect(e.do("POST", "/api/v1/admins", admin, map[string]string{"username": "olga", "password": password, "role": "operator"}), 409, "duplicate")
	e.expect(e.do("POST", "/api/v1/admins", admin, map[string]string{"username": "ivan", "password": password, "role": "root"}), 400, "unknown role")
	e.expect(e.do("POST", "/api/v1/admins", admin, map[string]string{"username": "ivan", "password": "short", "role": "operator"}), 400, "weak password")
	olga := e.expect(e.do("POST", "/api/v1/sessions", "", map[string]string{"username": "olga", "password": password}), 201, "login").body["token"].(string)
	who := e.expect(e.do("GET", "/api/v1/whoami", olga, nil), 200, "whoami").body
	if who["role"] != "operator" {
		t.Fatalf("whoami: %v", who)
	}
	e.expect(e.do("PATCH", "/api/v1/admins/"+id, admin, map[string]string{"role": "read_only"}), 204, "change role")
	e.expect(e.do("GET", "/api/v1/whoami", olga, nil), 401, "session after a role change")
	olga = e.expect(e.do("POST", "/api/v1/sessions", "", map[string]string{"username": "olga", "password": password}), 201, "login").body["token"].(string)
	e.expect(e.do("POST", "/api/v1/nodes", olga, map[string]string{"name": "eu-1"}), 403, "read-only creates a node")
	e.expect(e.do("PATCH", "/api/v1/admins/"+id, admin, map[string]bool{"disabled": true}), 204, "disable")
	e.expect(e.do("GET", "/api/v1/whoami", olga, nil), 401, "session after disabling")
	e.expect(e.do("POST", "/api/v1/sessions", "", map[string]string{"username": "olga", "password": password}), 401, "a disabled account logs in")
	list := e.expect(e.do("GET", "/api/v1/admins", admin, nil), 200, "list").body["admins"].([]any)
	if len(list) != 2 || strings.Contains(e.do("GET", "/api/v1/admins", admin, nil).raw, "pbkdf2") {
		t.Fatalf("accounts: %v", list)
	}
	e.expect(e.do("PATCH", "/api/v1/admins/"+id, admin, map[string]bool{"disabled": false}), 204, "enable")
	e.expect(e.do("POST", "/api/v1/sessions", "", map[string]string{"username": "olga", "password": password}), 201, "enabled again")
	var actions []string
	rows, err := e.pool.Query(testCtx(t), `SELECT action FROM mimas.audit_events WHERE action LIKE 'admin.%' AND action <> 'admin.setup' ORDER BY id`)
	if err != nil {
		t.Fatal(err)
	}
	for rows.Next() {
		var a string
		if err := rows.Scan(&a); err != nil {
			t.Fatal(err)
		}
		actions = append(actions, a)
	}
	if strings.Join(actions, " ") != "admin.create admin.role.change admin.disable admin.enable" {
		t.Fatalf("audit: %v", actions)
	}
	if n := count(t, e, `SELECT count(*) FROM mimas.audit_events WHERE details::text LIKE '%' || $1 || '%'`, password); n != 0 {
		t.Fatal("a password is in the audit log")
	}
	if strings.Contains(e.logs.String(), password) {
		t.Fatal("a password is in the log")
	}
}

func TestTheLastAdministratorStays(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	admin := e.login()
	id := adminID(t, e, "admin")
	for name, body := range map[string]any{
		"demote":  map[string]string{"role": "operator"},
		"disable": map[string]bool{"disabled": true},
	} {
		r := e.do("PATCH", "/api/v1/admins/"+id, admin, body)
		if r.status != 409 || r.body["error"] != "last_administrator" {
			t.Errorf("%s the last administrator: %d %s", name, r.status, r.raw)
		}
	}
	if n := count(t, e, `SELECT count(*) FROM mimas.admins WHERE role = 'administrator' AND disabled_at IS NULL`); n != 1 {
		t.Fatalf("%d active administrators", n)
	}
	e.expect(e.do("GET", "/api/v1/whoami", admin, nil), 200, "the session stays")
}

// Two administrators demote each other at the same moment. A separate
// transaction holds both account rows until both requests wait for them, so
// they truly overlap. The code locks every active administrator before it
// reads them: the second request then sees the first change and answers 409
// last_administrator itself, not through the database's own check (that
// would be 500).
func TestParallelDemotionsLeaveAnAdministrator(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	admin := e.login()
	r := e.expect(e.do("POST", "/api/v1/admins", admin, map[string]string{"username": "second", "password": password, "role": "administrator"}), 201, "create")
	second := r.body["id"].(string)
	first := adminID(t, e, "admin")
	other := e.expect(e.do("POST", "/api/v1/sessions", "", map[string]string{"username": "second", "password": password}), 201, "login").body["token"].(string)
	blocker, err := e.pool.Begin(testCtx(t))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = blocker.Rollback(context.Background()) })
	if _, err := blocker.Exec(testCtx(t), `SELECT id FROM mimas.admins FOR UPDATE`); err != nil {
		t.Fatal(err)
	}
	var wg sync.WaitGroup
	statuses := make([]int, 2)
	for i, call := range []struct{ session, target string }{{admin, second}, {other, first}} {
		wg.Add(1)
		go func() {
			defer wg.Done()
			statuses[i] = e.do("PATCH", "/api/v1/admins/"+call.target, call.session, map[string]string{"role": "operator"}).status
		}()
	}
	deadline := time.Now().Add(30 * time.Second)
	for count(t, e, `SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND query LIKE '%mimas.admins%'`) < 2 {
		if time.Now().After(deadline) {
			t.Fatal("the two demotions never waited for the account rows")
		}
		time.Sleep(20 * time.Millisecond)
	}
	if err := blocker.Commit(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	wg.Wait()
	slices.Sort(statuses)
	if statuses[0] != 204 || statuses[1] != 409 {
		t.Fatalf("statuses %v, want one 204 and one 409 last_administrator", statuses)
	}
	if active := count(t, e, `SELECT count(*) FROM mimas.admins WHERE role = 'administrator' AND disabled_at IS NULL`); active != 1 {
		t.Fatalf("%d active administrators", active)
	}
}

// The database keeps an administrator even if the application forgot to.
func TestTheDatabaseKeepsAnActiveAdministrator(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	for _, sql := range []string{
		`UPDATE mimas.admins SET role = 'operator'`,
		`UPDATE mimas.admins SET disabled_at = now()`,
	} {
		if _, err := e.pool.Exec(testCtx(t), sql); err == nil {
			t.Errorf("the database accepted: %s", sql)
		}
	}
}

func TestChangingTheOwnPasswordEndsOtherSessions(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	first, second := e.login(), e.login()
	next := password + " and more"
	e.expect(e.do("PUT", "/api/v1/me/password", first, map[string]string{"current_password": "wrong", "new_password": next}), 401, "wrong current")
	e.expect(e.do("PUT", "/api/v1/me/password", first, map[string]string{"current_password": password, "new_password": next}), 204, "change")
	e.expect(e.do("GET", "/api/v1/whoami", second, nil), 401, "the other session")
	e.expect(e.do("GET", "/api/v1/whoami", first, nil), 200, "the own session")
	e.expect(e.do("POST", "/api/v1/sessions", "", map[string]string{"username": "admin", "password": next}), 201, "new password")
}

// §14.7, ADR-0023 п.17: every catalogued error has a stable snake_case code
// and complete Russian and English texts with the next action; every error
// reply carries the correlation_id of its access log line.
func TestTheErrorCatalogIsComplete(t *testing.T) {
	code := regexp.MustCompile(`^[a-z]+(_[a-z]+)*$`)
	if len(catalog) < 20 {
		t.Fatalf("catalog of %d entries", len(catalog))
	}
	for name, e := range catalog {
		if name != e.Code || !code.MatchString(e.Code) || e.Status < 400 || e.Status > 599 ||
			e.RU == "" || e.EN == "" || e.NextRU == "" || e.NextEN == "" || !regexp.MustCompile(`[а-яА-Я]`).MatchString(e.RU+e.NextRU) {
			t.Errorf("incomplete catalog entry %q: %+v", name, e)
		}
	}
}

func TestErrorRepliesCarryTheCatalogAndTheCorrelationID(t *testing.T) {
	e := newEnv(t)
	for _, r := range []response{
		e.do("GET", "/api/v1/whoami", "", nil),
		e.do("GET", "/api/v1/no-such-route", "", nil),
		e.do("PATCH", "/api/v1/whoami", "", nil),
		e.do("POST", "/api/v1/sessions", "", "not json"),
	} {
		entry := catalog[r.body["error"].(string)]
		id, _ := r.body["correlation_id"].(string)
		text, _ := r.body["text"].(map[string]any)
		next, _ := r.body["next"].(map[string]any)
		if entry == nil || entry.Status != r.status || len(id) != 32 || r.header.Get("X-Correlation-ID") != id ||
			text["ru"] != entry.RU || text["en"] != entry.EN || next["ru"] != entry.NextRU || next["en"] != entry.NextEN {
			t.Errorf("error reply: %d %s", r.status, r.raw)
		}
		if !strings.Contains(e.logs.String(), `"correlation_id":"`+id+`"`) {
			t.Errorf("correlation_id %s is not in the access log", id)
		}
	}
}

// No reply of the API bypasses the catalog: the package never writes an
// error with http.Error or a hand-made "error" field.
func TestNoErrorReplyBypassesTheCatalog(t *testing.T) {
	files, err := filepath.Glob("*.go")
	if err != nil {
		t.Fatal(err)
	}
	fset := token.NewFileSet()
	for _, file := range files {
		if strings.HasSuffix(file, "_test.go") {
			continue
		}
		src, err := os.ReadFile(file)
		if err != nil {
			t.Fatal(err)
		}
		f, err := parser.ParseFile(fset, file, src, 0)
		if err != nil {
			t.Fatal(err)
		}
		ast.Inspect(f, func(n ast.Node) bool {
			switch n := n.(type) {
			case *ast.SelectorExpr:
				if id, ok := n.X.(*ast.Ident); ok && id.Name == "http" && (n.Sel.Name == "Error" || n.Sel.Name == "NotFound") {
					t.Errorf("%s: http.%s bypasses the error catalog", fset.Position(n.Pos()), n.Sel.Name)
				}
			case *ast.BasicLit:
				if n.Value == `"error"` && file != "errors.go" {
					t.Errorf("%s: a hand-made error field", fset.Position(n.Pos()))
				}
			}
			return true
		})
	}
}
