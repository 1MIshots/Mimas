package control

import (
	"encoding/json"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/commands"
)

// Codex review of PR #25 (2026-11-30): the stored payload and its checksum
// were the compact request bytes, but the JSON encoder of the reply escaped
// <, > and & inside the raw payload, so the node received other bytes than
// the checksum covered. The payload is read as json.RawMessage, exactly the
// bytes the node gets, for payloads with HTML characters, Unicode, escapes,
// nesting and U+2028.
func TestWirePayloadMatchesItsChecksum(t *testing.T) {
	e := newEnv(t)
	id := e.node("review-wire")
	cert, _ := e.enroll(id)
	client := e.client(&cert, 0)
	if status, _ := e.post(client, "/v1/hello", map[string]any{"control_epoch": 1, "protocol_versions": []int{1}, "agent_version": "review", "command_kinds": []string{"ping"}}); status != 200 {
		t.Fatalf("hello status %d", status)
	}
	payloads := []string{
		`{"message":"<tag>&value>"}`,
		`{"text":"Привет, 世界 🙂"}`,
		`{"escaped":"quote \" backslash \\ unicode ` + `\` + `u00e9 ` + `\` + `u003c tab\t"}`, // JSON escapes kept as written
		`{"nested":{"list":[1,2.5,true,null,{"deep":["<a>"]}],"empty":{}}}`,
		"{\"separator\":\"line paragraph \"}",
	}
	queued := map[string]string{}
	for _, p := range payloads {
		c, err := e.cmds.Enqueue(testCtx(t), id, commands.KindPing, json.RawMessage(p), time.Hour)
		if err != nil {
			t.Fatalf("enqueue %s: %v", p, err)
		}
		queued[c.ID] = string(c.Payload)
	}
	request, err := http.NewRequest("POST", "https://"+e.addr+"/v1/commands/poll", strings.NewReader(`{}`))
	if err != nil {
		t.Fatal(err)
	}
	request.Header.Set("Content-Type", "application/json")
	response, err := client.Do(request)
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	var body struct {
		Commands []struct {
			CommandID string          `json:"command_id"`
			Payload   json.RawMessage `json:"payload"`
			Checksum  string          `json:"checksum"`
		} `json:"commands"`
	}
	if err := json.NewDecoder(response.Body).Decode(&body); err != nil {
		t.Fatal(err)
	}
	if response.StatusCode != 200 || len(body.Commands) != len(payloads) {
		t.Fatalf("poll status %d, commands %d", response.StatusCode, len(body.Commands))
	}
	for _, got := range body.Commands {
		if commands.Checksum(got.Payload) != got.Checksum || string(got.Payload) != queued[got.CommandID] {
			t.Fatalf("payload changed in JSON response: stored=%s wire=%s; wire checksum=%s advertised=%s",
				queued[got.CommandID], got.Payload, commands.Checksum(got.Payload), got.Checksum)
		}
	}
}
