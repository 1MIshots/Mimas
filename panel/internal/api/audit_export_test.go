package api

import (
	"encoding/json"
	"fmt"
	"mime"
	"net/http"
	"net/url"
	"reflect"
	"strconv"
	"strings"
	"testing"

	"github.com/1mishots/mimas/panel/internal/audit"
	"github.com/1mishots/mimas/panel/internal/auth"
)

func exportedEntries(t *testing.T, r response) []audit.Entry {
	t.Helper()
	media, _, err := mime.ParseMediaType(r.header.Get("Content-Type"))
	if err != nil || media != "application/x-ndjson" {
		t.Fatalf("export Content-Type: %q, %v", media, err)
	}
	disposition, params, err := mime.ParseMediaType(r.header.Get("Content-Disposition"))
	if err != nil || disposition != "attachment" || params["filename"] != "mimas-audit.ndjson" {
		t.Fatalf("export Content-Disposition: %q, %v, %v", disposition, params, err)
	}
	if r.header.Get("Cache-Control") != "no-store" {
		t.Fatal("export is cacheable")
	}
	if r.raw == "" {
		return nil
	}
	if !strings.HasSuffix(r.raw, "\n") {
		t.Fatal("the last NDJSON record is truncated")
	}
	var entries []audit.Entry
	for _, line := range strings.Split(strings.TrimSuffix(r.raw, "\n"), "\n") {
		var event audit.Entry
		if err := json.Unmarshal([]byte(line), &event); err != nil {
			t.Fatalf("line is not one JSON record: %v", err)
		}
		entries = append(entries, event)
	}
	return entries
}

func addExportEvent(t *testing.T, e *env, action, id string) int64 {
	t.Helper()
	ctx := testCtx(t)
	want := audit.Event{Action: action, TargetKind: "probe", TargetID: id, Details: map[string]any{"note": "Пример\nсо второй строкой"}}
	if err := audit.RecordAlone(ctx, e.pool, want); err != nil {
		t.Fatal(err)
	}
	var seq int64
	if err := e.pool.QueryRow(ctx, "SELECT id FROM mimas.audit_events WHERE action=$1 AND target_id=$2", action, id).Scan(&seq); err != nil {
		t.Fatal(err)
	}
	return seq
}

func TestAuditExportEndsAtItsOriginalCeilingAndAuditsEachPage(t *testing.T) {
	e := newEnvWith(t, nil)
	e.setUp()
	session := e.login()
	e.confirm(session, "admin")
	start := addExportEvent(t, e, "review.probe", "before")
	firstID := addExportEvent(t, e, "review.probe", "first")
	lastID := addExportEvent(t, e, "review.probe", "second")

	path := fmt.Sprintf("/api/v1/audit/export?limit=1&after=%d", start)
	first := e.expect(e.do("POST", path, session, nil), http.StatusOK, "first export page")
	ceiling, cursor := first.header.Get("X-Mimas-Audit-Through"), first.header.Get("X-Mimas-Next-After")
	if ceiling != strconv.FormatInt(lastID, 10) || cursor != strconv.FormatInt(firstID, 10) {
		t.Fatalf("first page headers: through=%q after=%q", ceiling, cursor)
	}
	if got := exportedEntries(t, first); len(got) != 1 || got[0].ID != firstID || !strings.Contains(string(got[0].Details), "Пример") {
		t.Fatalf("first page: %+v", got)
	}
	addExportEvent(t, e, "review.probe", "arrived-during-export")
	second := e.expect(e.do("POST", "/api/v1/audit/export?limit=1&after="+cursor+"&through="+ceiling, session, nil),
		http.StatusOK, "last export page")
	if got := exportedEntries(t, second); len(got) != 1 || got[0].ID != lastID {
		t.Fatalf("last page: %+v", got)
	}
	if second.header.Get("X-Mimas-Audit-Through") != ceiling || second.header.Get("X-Mimas-Next-After") != "" {
		t.Fatal("the export crossed its ceiling or continued after the last row")
	}

	rows, err := audit.New(e.pool).List(testCtx(t), audit.Filter{Action: "audit.export"}, 0, 10)
	if err != nil || len(rows) != 2 {
		t.Fatalf("export audit records: %d %v", len(rows), err)
	}
	for i, row := range rows {
		if row.Actor != (audit.Actor{Kind: audit.ActorAdmin, ID: "admin"}) || row.TargetKind != "audit" || row.Outcome != "prepared" {
			t.Fatalf("export audit %d actor or outcome: %+v", i, row)
		}
		var details struct {
			After   int64 `json:"after"`
			Through int64 `json:"through"`
			FirstID int64 `json:"first_id"`
			LastID  int64 `json:"last_id"`
			Count   int   `json:"count"`
		}
		if err := json.Unmarshal(row.Details, &details); err != nil {
			t.Fatal(err)
		}
		wantAfter, wantID := start, firstID
		if i == 1 {
			wantAfter, wantID = firstID, lastID
		}
		if details.After != wantAfter || details.Through != lastID || details.FirstID != wantID || details.LastID != wantID || details.Count != 1 {
			t.Fatalf("export audit %d details: %+v", i, details)
		}
	}
}

func TestAuditExportMatchesListingFiltersAndAuditsEmptyPages(t *testing.T) {
	e := newEnvWith(t, nil)
	e.setUp()
	session := e.login()
	e.confirm(session, "admin")
	addExportEvent(t, e, "review.probe", "test-target")
	addExportEvent(t, e, "review.probe", "other-target")
	addExportEvent(t, e, "review.other", "test-target")

	query := url.Values{"action": {"review.probe"}, "target_id": {"test-target"}}.Encode()
	list := e.expect(e.do("GET", "/api/v1/audit?"+query, session, nil), http.StatusOK, "audit list")
	data, err := json.Marshal(list.body["events"])
	if err != nil {
		t.Fatal(err)
	}
	var want []audit.Entry
	if err := json.Unmarshal(data, &want); err != nil || len(want) != 1 {
		t.Fatalf("list fixture: %d %v", len(want), err)
	}
	r := e.expect(e.do("POST", "/api/v1/audit/export?"+query, session, nil), http.StatusOK, "filtered export")
	got := exportedEntries(t, r)
	if len(got) != 1 {
		t.Fatalf("got %d entries", len(got))
	}
	// Compare objects. Re-encoding the listing may have ordered the keys in details differently.
	gotDetails, wantDetails := got[0].Details, want[0].Details
	got[0].Details, want[0].Details = nil, nil
	if !reflect.DeepEqual(got, want) || string(gotDetails) != string(wantDetails) {
		t.Fatalf("filter or audit fields differ: %+v %+v", got, want)
	}

	const marker = "unmatched-typed-value"
	r = e.expect(e.do("POST", "/api/v1/audit/export?action=review.probe&target_id="+marker, session, nil),
		http.StatusOK, "empty export")
	if got := exportedEntries(t, r); len(got) != 0 || r.header.Get("X-Mimas-Next-After") != "" {
		t.Fatal("empty result has content or another page")
	}
	events, err := audit.New(e.pool).List(testCtx(t), audit.Filter{Action: "audit.export"}, 0, 10)
	if err != nil || len(events) != 2 {
		t.Fatalf("audit records: %d %v", len(events), err)
	}
	if !strings.Contains(string(events[1].Details), `"count": 0`) || strings.Contains(string(events[1].Details)+e.logs.String(), marker) {
		t.Fatal("the empty export was not audited correctly or leaked an input")
	}
}

func TestAuditExportNeedsTheAdministratorsOwnConfirmationAndCookieCSRF(t *testing.T) {
	e := newEnvWith(t, nil)
	e.setUp()
	session := e.login()
	const path = "/api/v1/audit/export"
	expect := func(r response, status int, code string) {
		t.Helper()
		e.expect(r, status, code)
		if r.body["error"] != code {
			t.Fatalf("error %v, want %q", r.body["error"], code)
		}
		if r.header.Get("Content-Disposition") != "" || r.header.Get("X-Mimas-Audit-Through") != "" {
			t.Fatal("refusal exposed attachment metadata")
		}
	}
	expect(e.do("POST", path, "", nil), 401, "unauthenticated")
	expect(e.do("POST", path, session, nil), 403, "confirmation_required")
	e.confirm(session, "admin")
	other := e.sessionFor("admin")
	expect(e.do("POST", path, other, nil), 403, "confirmation_required")
	waiting := e.expect(e.do("POST", "/api/v1/sessions", "", map[string]string{"username": "admin", "password": password}), 201, "password step")
	expect(e.do("POST", path, waiting.body["token"].(string), nil), 403, "second_factor_required")
	for _, role := range []auth.Role{auth.RoleOperator, auth.RoleReadOnly} {
		name := "audit-" + strings.ReplaceAll(string(role), "_", "-")
		if _, err := e.svc.CreateAdmin(testCtx(t), name, password, role); err != nil {
			t.Fatal(err)
		}
		full := e.sessionFor(name)
		e.confirm(full, name)
		expect(e.do("POST", path, full, nil), 403, "forbidden")
	}
	_, token := e.apiToken(session, auth.Scopes()...)
	expect(e.do("POST", path, token, nil), 403, "forbidden")

	b := e.webLogin("admin")
	e.expect(e.request("POST", "/api/v1/sessions/current/confirmation", map[string]string{"code": e.code("admin")}, b.headers(nil)), 200, "cookie confirmation")
	expect(e.request("POST", path, nil, b.headers(func(h map[string]string) { delete(h, "X-Mimas-CSRF") })), 403, "csrf_failed")
	expect(e.request("POST", path, nil, b.headers(func(h map[string]string) { h["Origin"] = "https://other.invalid" })), 403, "csrf_failed")
	if n := count(t, e, "SELECT count(*) FROM mimas.audit_events WHERE action='audit.export'"); n != 0 {
		t.Fatalf("refused exports wrote %d records", n)
	}
	good := e.expect(e.request("POST", path, nil, b.headers(nil)), 200, "confirmed cookie export")
	if got := exportedEntries(t, good); len(got) == 0 {
		t.Fatal("confirmed cookie export was empty")
	}
}

func TestAuditExportRejectsMalformedQueriesWithoutAnAuditRecord(t *testing.T) {
	e := newEnvWith(t, nil)
	e.setUp()
	session := e.login()
	e.confirm(session, "admin")
	for _, bad := range []string{"limit=0", "limit=501", "after=-1", "after=no", "through=", "through=-1", "through=x",
		"through=9223372036854775807", "after=2&through=1", "limit=1&limit=2", "action=review.probe&target_id=%ZZ", "action=BAD",
		"taget_id=typo"} {
		r := e.expect(e.do("POST", "/api/v1/audit/export?"+bad, session, nil), 400, bad)
		if r.header.Get("Content-Disposition") != "" {
			t.Fatal("invalid input returned an attachment")
		}
	}
	if n := count(t, e, "SELECT count(*) FROM mimas.audit_events WHERE action='audit.export'"); n != 0 {
		t.Fatalf("invalid exports wrote %d records", n)
	}
}
