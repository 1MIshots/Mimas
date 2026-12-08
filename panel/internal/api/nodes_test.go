package api

import (
	"encoding/json"
	"log/slog"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/jackc/pgx/v5"

	"github.com/1mishots/mimas/panel/internal/auth"
	"github.com/1mishots/mimas/panel/internal/commands"
)

// ADR-0019: only an administrator session manages nodes and their tokens.

func TestAdministratorManagesNodesAndEnrollmentTokens(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	session := e.login()
	r := e.expect(e.do("POST", "/api/v1/nodes", session, map[string]string{"name": "eu-1"}), 201, "create node")
	id := r.body["id"].(string)
	e.expect(e.do("POST", "/api/v1/nodes", session, map[string]string{"name": "eu-1"}), 409, "duplicate name")
	e.expect(e.do("POST", "/api/v1/nodes", session, map[string]string{"name": "EU 1"}), 400, "bad name")
	r = e.expect(e.do("POST", "/api/v1/nodes/"+id+"/enrollment-tokens", session, map[string]string{"expires_in": "1h"}), 201, "token")
	token := r.body["token"].(string)
	if !strings.HasPrefix(token, "mimas_enroll_") || len(r.body["ca_fingerprint"].(string)) != 64 || r.header.Get("Cache-Control") != "no-store" {
		t.Fatalf("token reply: %s", r.raw)
	}
	e.expect(e.do("POST", "/api/v1/nodes/"+id+"/enrollment-tokens", session, map[string]string{"expires_in": "48h"}), 400, "too long token")
	e.expect(e.do("POST", "/api/v1/nodes/00000000-0000-0000-0000-000000000000/enrollment-tokens", session, map[string]string{"expires_in": "1h"}), 404, "unknown node")
	r = e.expect(e.do("GET", "/api/v1/nodes", session, nil), 200, "list")
	if strings.Contains(r.raw, token) || !strings.Contains(r.raw, `"name":"eu-1"`) {
		t.Fatalf("list: %s", r.raw)
	}
	e.expect(e.do("DELETE", "/api/v1/nodes/"+id+"/certificate", session, nil), 204, "revoke")
	e.expect(e.do("DELETE", "/api/v1/nodes/not-a-node/certificate", session, nil), 404, "revoke unknown")
	if logs := e.logs.String(); strings.Contains(logs, token) || strings.Contains(logs, token[len("mimas_enroll_"):]) {
		t.Fatal("enrollment token in the log")
	}
}

func TestAPITokensCannotManageNodes(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	session := e.login()
	_, token := e.apiToken(session, auth.Scopes()...)
	e.expect(e.do("POST", "/api/v1/nodes", token, map[string]string{"name": "eu-1"}), 403, "API token creates a node")
	e.expect(e.do("GET", "/api/v1/nodes", token, nil), 403, "API token lists nodes")
}

func TestNodeRoutesAnswer503WithoutAControlEndpoint(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	session := e.login()
	logger := slog.New(slog.NewTextHandler(e.logs, nil))
	svc, err := auth.NewService(e.pool, auth.Hasher{Iterations: 1000}, auth.DefaultPolicy(), testKeys(t, e.pool))
	if err != nil {
		t.Fatal(err)
	}
	srv := httptest.NewServer(mustAPI(t, svc, e.pool, nil, logger, confirmedForTests{}))
	defer srv.Close()
	e.url = srv.URL
	e.expect(e.do("GET", "/api/v1/nodes", session, nil), 503, "no control endpoint")
}

func TestAdministratorQueuesCommandsOnlyOfDeclaredKinds(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	session := e.login()
	id := e.expect(e.do("POST", "/api/v1/nodes", session, map[string]string{"name": "eu-1"}), 201, "create node").body["id"].(string)
	body := map[string]any{"kind": "ping", "payload": map[string]int{"n": 1}, "deadline_in": "10m"}
	r := e.expect(e.do("POST", "/api/v1/nodes/"+id+"/commands", session, body), 409, "node never declared ping")
	if r.body["error"] != "unsupported_by_node" {
		t.Fatalf("reply: %s", r.raw)
	}
	if _, err := e.pool.Exec(testCtx(t), `UPDATE mimas.nodes SET command_kinds = ARRAY['ping'] WHERE id = $1`, id); err != nil {
		t.Fatal(err)
	}
	r = e.expect(e.do("POST", "/api/v1/nodes/"+id+"/commands", session, body), 201, "queue ping")
	if r.body["seq"].(float64) != 1 || r.body["state"] != "queued" {
		t.Fatalf("queued: %s", r.raw)
	}
	e.expect(e.do("POST", "/api/v1/nodes/"+id+"/commands", session, map[string]any{"kind": "shell", "payload": map[string]int{}, "deadline_in": "10m"}), 400, "unknown kind")
	e.expect(e.do("POST", "/api/v1/nodes/"+id+"/commands", session, map[string]any{"kind": "ping", "payload": map[string]int{}}), 400, "no deadline")
	e.expect(e.do("POST", "/api/v1/nodes/00000000-0000-0000-0000-000000000000/commands", session, body), 404, "unknown node")
	r = e.expect(e.do("GET", "/api/v1/nodes/"+id+"/commands", session, nil), 200, "list")
	if list := r.body["commands"].([]any); len(list) != 1 {
		t.Fatalf("list: %s", r.raw)
	}
	_, token := e.apiToken(session, auth.Scopes()...)
	e.expect(e.do("POST", "/api/v1/nodes/"+id+"/commands", token, body), 403, "API token queues a command")
}

// ADR-0024 п. 3: in recovery mode no new command enters a queue, and the
// refused one takes no number; the catalog names the mode.
func TestNoCommandIsQueuedInRecoveryMode(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	session := e.login()
	id := e.expect(e.do("POST", "/api/v1/nodes", session, map[string]string{"name": "eu-1"}), 201, "create node").body["id"].(string)
	if _, err := e.pool.Exec(testCtx(t), `UPDATE mimas.nodes SET command_kinds = ARRAY['ping'] WHERE id = $1`, id); err != nil {
		t.Fatal(err)
	}
	owner, err := pgx.Connect(testCtx(t), e.owner)
	if err != nil {
		t.Fatal(err)
	}
	defer owner.Close(testCtx(t))
	if _, err := owner.Exec(testCtx(t), `INSERT INTO mimas.recovery_mode (restore_id, backup_sha256, backup_created_at)
		VALUES (gen_random_uuid(), repeat('ab', 32), now())`); err != nil {
		t.Fatal(err)
	}
	body := map[string]any{"kind": "ping", "payload": map[string]int{"n": 1}, "deadline_in": "10m"}
	r := e.expect(e.do("POST", "/api/v1/nodes/"+id+"/commands", session, body), 409, "queue in recovery mode")
	if next, _ := r.body["next"].(map[string]any); r.body["error"] != "recovery_mode" || next["ru"] == "" || next["ru"] == nil {
		t.Fatalf("reply: %s", r.raw)
	}
	if _, err := owner.Exec(testCtx(t), `DELETE FROM mimas.recovery_mode`); err != nil {
		t.Fatal(err)
	}
	r = e.expect(e.do("POST", "/api/v1/nodes/"+id+"/commands", session, body), 201, "queue after recovery mode")
	if r.body["seq"].(float64) != 1 {
		t.Fatalf("the refused command took a number: %s", r.raw)
	}
}

// The administrator sees the same payload bytes the checksum covers (Codex
// review of PR #25: the reply encoder escaped HTML characters).
func TestCommandReplyCarriesThePayloadBytesOfItsChecksum(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	session := e.login()
	id := e.expect(e.do("POST", "/api/v1/nodes", session, map[string]string{"name": "eu-1"}), 201, "create node").body["id"].(string)
	if _, err := e.pool.Exec(testCtx(t), `UPDATE mimas.nodes SET command_kinds = ARRAY['ping'] WHERE id = $1`, id); err != nil {
		t.Fatal(err)
	}
	r := e.expect(e.do("POST", "/api/v1/nodes/"+id+"/commands", session,
		`{"kind":"ping","payload":{"message":"<tag>&value>"},"deadline_in":"10m"}`), 201, "queue")
	var body struct {
		Payload  json.RawMessage `json:"payload"`
		Checksum string          `json:"checksum"`
	}
	if err := json.Unmarshal([]byte(r.raw), &body); err != nil {
		t.Fatal(err)
	}
	if string(body.Payload) != `{"message":"<tag>&value>"}` || commands.Checksum(body.Payload) != body.Checksum {
		t.Fatalf("payload %s with checksum %s", body.Payload, body.Checksum)
	}
}
