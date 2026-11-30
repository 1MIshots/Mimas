package control

import (
	"crypto/tls"
	"encoding/json"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/commands"
)

// Step 5b over mutual TLS (polling transport): delivery, acknowledgement,
// capabilities from hello.

func TestCommandsAreDeliveredAndAcknowledgedOverMutualTLS(t *testing.T) {
	e := newEnv(t)
	id := e.node("eu-1")
	cert, _ := e.enroll(id)
	c := e.client(&cert, 0)
	if status, out := e.post(c, "/v1/hello", map[string]any{"control_epoch": 1, "protocol_versions": []int{1}, "agent_version": "0.1.0", "command_kinds": []string{"ping"}}); status != 200 {
		t.Fatalf("hello: %d %v", status, out)
	}
	queued, err := e.cmds.Enqueue(testCtx(t), id, commands.KindPing, json.RawMessage(`{"n":1}`), time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	status, out := e.post(c, "/v1/commands/poll", map[string]any{})
	list, _ := out["commands"].([]any)
	if status != 200 || len(list) != 1 || out["blocked"] != nil {
		t.Fatalf("poll: %d %v", status, out)
	}
	got := list[0].(map[string]any)
	payload, _ := json.Marshal(got["payload"])
	if got["command_id"] != queued.ID || got["seq"].(float64) != 1 || got["kind"] != "ping" ||
		got["checksum"] != commands.Checksum(payload) || got["checksum"] != queued.Checksum {
		t.Fatalf("delivered command: %v", got)
	}
	status, out = e.post(c, "/v1/commands/ack", map[string]any{"acks": []map[string]any{
		{"command_id": queued.ID, "seq": 1, "state": "applied"},
		{"command_id": queued.ID, "seq": 1, "state": "failed"},
		{"command_id": "00000000-0000-0000-0000-000000000000", "seq": 9, "state": "applied"},
	}})
	results, _ := out["results"].([]any)
	if status != 200 || len(results) != 3 {
		t.Fatalf("ack: %d %v", status, out)
	}
	for i, want := range []string{"recorded", "conflict", "not_found"} {
		if r := results[i].(map[string]any); r["status"] != want {
			t.Fatalf("ack %d: %v, want %s", i, r, want)
		}
	}
	if status, out = e.post(c, "/v1/commands/poll", map[string]any{}); status != 200 || len(out["commands"].([]any)) != 0 {
		t.Fatalf("poll after ack: %d %v", status, out)
	}
	stored, _ := e.cmds.List(testCtx(t), id, 0, 1000)
	if stored[0].State != commands.StateApplied {
		t.Fatalf("command after ack: %+v", stored[0])
	}
}

func TestANodeCannotAcknowledgeAnotherNodesCommand(t *testing.T) {
	e := newEnv(t)
	a, b := e.node("eu-1"), e.node("eu-2")
	certA, _ := e.enroll(a)
	certB, _ := e.enroll(b)
	for _, cert := range []*tls.Certificate{&certA, &certB} {
		e.post(e.client(cert, 0), "/v1/hello", map[string]any{"control_epoch": 1, "protocol_versions": []int{1}, "agent_version": "0.1.0", "command_kinds": []string{"ping"}})
	}
	cmd, _ := e.cmds.Enqueue(testCtx(t), a, commands.KindPing, json.RawMessage(`{}`), time.Hour)
	e.post(e.client(&certA, 0), "/v1/commands/poll", map[string]any{})
	if _, out := e.post(e.client(&certB, 0), "/v1/commands/poll", map[string]any{}); len(out["commands"].([]any)) != 0 {
		t.Fatalf("b received a's command: %v", out)
	}
	_, out := e.post(e.client(&certB, 0), "/v1/commands/ack", map[string]any{"acks": []map[string]any{{"command_id": cmd.ID, "seq": 1, "state": "applied"}}})
	if r := out["results"].([]any)[0].(map[string]any); r["status"] != "forbidden" {
		t.Fatalf("b acknowledged a's command: %v", out)
	}
	if status, _ := e.post(e.client(&certB, 0), "/v1/commands/ack", map[string]any{"node_id": a, "acks": []map[string]any{}}); status != 403 {
		t.Fatalf("ack claiming another node id: %d", status)
	}
	stored, _ := e.cmds.List(testCtx(t), a, 0, 1000)
	if stored[0].State != commands.StateDelivered {
		t.Fatalf("a's command after b's ack: %+v", stored[0])
	}
}

func TestHelloWithoutAKindBlocksItsCommandsVisibly(t *testing.T) {
	e := newEnv(t)
	id := e.node("eu-1")
	cert, _ := e.enroll(id)
	c := e.client(&cert, 0)
	e.post(c, "/v1/hello", map[string]any{"control_epoch": 1, "protocol_versions": []int{1}, "agent_version": "0.2.0", "command_kinds": []string{"ping"}})
	if _, err := e.cmds.Enqueue(testCtx(t), id, commands.KindPing, json.RawMessage(`{}`), time.Hour); err != nil {
		t.Fatal(err)
	}
	// The node comes back with an older agent that does not know ping (N-1).
	e.post(c, "/v1/hello", map[string]any{"control_epoch": 1, "protocol_versions": []int{1}, "agent_version": "0.1.0", "command_kinds": []string{}})
	status, out := e.post(c, "/v1/commands/poll", map[string]any{})
	blocked, _ := out["blocked"].(map[string]any)
	if status != 200 || len(out["commands"].([]any)) != 0 || blocked == nil || blocked["seq"].(float64) != 1 {
		t.Fatalf("poll by an older agent: %d %v", status, out)
	}
}

func TestCommandRoutesNeedTheCurrentCertificate(t *testing.T) {
	e := newEnv(t)
	for _, path := range []string{"/v1/commands/poll", "/v1/commands/ack"} {
		if status, _ := e.post(e.client(nil, 0), path, map[string]any{}); status != 401 {
			t.Fatalf("%s without a certificate: %d", path, status)
		}
	}
}
