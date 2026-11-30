package control

import (
	"bufio"
	"crypto/tls"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/commands"
)

// Step 5c (ADR-0007): an HTTP/2 stream of NDJSON lines over mutual TLS, on
// the same queue as polling. The node writes acknowledgements and heartbeats;
// the panel writes commands, results, receipts and a final close.

var fastTiming = Timing{StreamTick: 100 * time.Millisecond, StreamSilence: 1500 * time.Millisecond}

type stream struct {
	t     *testing.T
	body  *io.PipeWriter
	resp  *http.Response
	lines chan map[string]any
}

func (e *env) openStream(cert *tls.Certificate) *stream {
	e.t.Helper()
	pr, pw := io.Pipe()
	req, err := http.NewRequest("POST", "https://"+e.addr+"/v1/stream", pr)
	if err != nil {
		e.t.Fatal(err)
	}
	req.Header.Set("Content-Type", "application/x-ndjson")
	tc := &tls.Config{RootCAs: e.ca.Pool(), ServerName: "127.0.0.1", Certificates: []tls.Certificate{*cert}}
	client := &http.Client{Transport: &http.Transport{TLSClientConfig: tc, ForceAttemptHTTP2: true}}
	resp, err := client.Do(req)
	if err != nil {
		e.t.Fatal(err)
	}
	if resp.StatusCode != 200 || resp.ProtoMajor != 2 {
		e.t.Fatalf("stream: %d over %s", resp.StatusCode, resp.Proto)
	}
	s := &stream{t: e.t, body: pw, resp: resp, lines: make(chan map[string]any, 64)}
	go func() {
		defer close(s.lines)
		scanner := bufio.NewScanner(resp.Body)
		scanner.Buffer(make([]byte, 0, 1<<16), 1<<20)
		for scanner.Scan() {
			var m map[string]any
			if err := json.Unmarshal(scanner.Bytes(), &m); err != nil {
				m = map[string]any{"type": "unparsable"}
			}
			m["_raw"] = scanner.Text() // the exact bytes of the line
			s.lines <- m
		}
	}()
	e.t.Cleanup(func() { _ = pw.Close(); resp.Body.Close() })
	return s
}

func (s *stream) send(v any) {
	s.t.Helper()
	data, _ := json.Marshal(v)
	if _, err := s.body.Write(append(data, '\n')); err != nil {
		s.t.Fatalf("send: %v", err)
	}
}

// next returns the next line of the given type, failing on the end of the
// stream or after timeout. Lines of other types are skipped.
func (s *stream) next(kind string, timeout time.Duration) map[string]any {
	s.t.Helper()
	deadline := time.After(timeout)
	for {
		select {
		case m, ok := <-s.lines:
			if !ok {
				s.t.Fatalf("stream ended while waiting for %s", kind)
			}
			if m["type"] == kind {
				return m
			}
		case <-deadline:
			s.t.Fatalf("no %s within %v", kind, timeout)
		}
	}
}

// ended waits for the stream to end and returns the reason of its close line.
func (s *stream) ended(timeout time.Duration) string {
	s.t.Helper()
	reason := ""
	deadline := time.After(timeout)
	for {
		select {
		case m, ok := <-s.lines:
			if !ok {
				return reason
			}
			if m["type"] == "close" {
				reason, _ = m["reason"].(string)
			}
		case <-deadline:
			s.t.Fatalf("stream still open after %v", timeout)
		}
	}
}

func (e *env) streamingNode(name string) (string, tls.Certificate) {
	e.t.Helper()
	id := e.node(name)
	cert, _ := e.enroll(id)
	if status, out := e.post(e.client(&cert, 0), "/v1/hello", map[string]any{"control_epoch": 1, "protocol_versions": []int{1}, "agent_version": "0.1.0",
		"command_kinds": []string{"ping"}}); status != 200 {
		e.t.Fatalf("hello: %d %v", status, out)
	}
	return id, cert
}

func (e *env) queue(nodeID string, n int) commands.Command {
	e.t.Helper()
	c, err := e.cmds.Enqueue(testCtx(e.t), nodeID, commands.KindPing, json.RawMessage(`{"n":`+strings.Repeat("1", n)+`}`), time.Hour)
	if err != nil {
		e.t.Fatal(err)
	}
	return c
}

func TestStreamDeliversCommandsAndAcceptsAcknowledgements(t *testing.T) {
	e := newEnvTiming(t, fastTiming)
	id, cert := e.streamingNode("eu-1")
	first, second := e.queue(id, 1), e.queue(id, 2)
	s := e.openStream(&cert)
	for _, want := range []commands.Command{first, second} {
		got := s.next("command", 3*time.Second)
		payload, _ := json.Marshal(got["payload"])
		if got["command_id"] != want.ID || got["seq"].(float64) != float64(want.Seq) || got["checksum"] != want.Checksum ||
			commands.Checksum(payload) != want.Checksum {
			t.Fatalf("command on the stream %v, want %+v", got, want)
		}
	}
	s.send(map[string]any{"type": "ack", "command_id": first.ID, "seq": 1, "state": "applied"})
	if r := s.next("ack_result", 3*time.Second); r["command_id"] != first.ID || r["status"] != "recorded" {
		t.Fatalf("ack result: %v", r)
	}
	// A command queued while the stream is open arrives without polling.
	third := e.queue(id, 3)
	if got := s.next("command", 3*time.Second); got["command_id"] != third.ID {
		t.Fatalf("new command: %v", got)
	}
	s.send(map[string]any{"type": "heartbeat", "nonce": "n-1", "agent_version": "0.1.0", "protocol_version": 1})
	s.next("heartbeat_receipt", 3*time.Second)
	time.Sleep(5 * fastTiming.StreamTick) // several delivery cycles
	list, _ := e.cmds.List(testCtx(t), id, 0, 1000)
	for _, c := range list {
		if c.DeliveryCount != 1 {
			t.Fatalf("seq %d delivered %d times on one stream", c.Seq, c.DeliveryCount)
		}
	}
	if list[0].State != commands.StateApplied || list[1].State != commands.StateDelivered {
		t.Fatalf("states: %s %s", list[0].State, list[1].State)
	}
}

func TestStreamKeepsTheWindowAndARedeliveryIsUnchanged(t *testing.T) {
	e := newEnvTiming(t, fastTiming)
	id, cert := e.streamingNode("eu-1")
	for i := 1; i <= commands.Window+2; i++ {
		e.queue(id, i)
	}
	s := e.openStream(&cert)
	var sent []map[string]any
	for range commands.Window {
		sent = append(sent, s.next("command", 3*time.Second))
	}
	select {
	case m := <-s.lines:
		if m["type"] == "command" {
			t.Fatalf("a command beyond the window: %v", m)
		}
	case <-time.After(5 * fastTiming.StreamTick):
	}
	_ = s.body.Close()
	s.ended(3 * time.Second)

	// Polling and a new stream share the contract: the same commands again.
	status, out := e.post(e.client(&cert, 0), "/v1/commands/poll", map[string]any{})
	polled := out["commands"].([]any)
	if status != 200 || len(polled) != commands.Window {
		t.Fatalf("poll after the stream: %d %v", status, out)
	}
	for i, p := range polled {
		got := p.(map[string]any)
		if got["command_id"] != sent[i]["command_id"] || got["checksum"] != sent[i]["checksum"] || got["deadline"] != sent[i]["deadline"] {
			t.Fatalf("redelivered %v, first sent %v", got, sent[i])
		}
	}
	again := e.openStream(&cert)
	if got := again.next("command", 3*time.Second); got["command_id"] != sent[0]["command_id"] {
		t.Fatalf("new stream starts with %v", got)
	}
}

func TestHeartbeatReceiptEchoesTheNonce(t *testing.T) {
	e := newEnvTiming(t, fastTiming)
	_, cert := e.streamingNode("eu-1")
	s := e.openStream(&cert)
	s.send(map[string]any{"type": "heartbeat", "nonce": "abc-123", "agent_version": "0.2.0", "protocol_version": 1})
	if r := s.next("heartbeat_receipt", 3*time.Second); r["nonce"] != "abc-123" || r["server_time"] == nil {
		t.Fatalf("receipt: %v", r)
	}
	list, _ := e.store.List(testCtx(t), "", 1000)
	if !list[0].Online || list[0].AgentVersion != "0.2.0" {
		t.Fatalf("node after a stream heartbeat: %+v", list[0])
	}
}

func TestASilentNodeIsDisconnected(t *testing.T) {
	e := newEnvTiming(t, fastTiming)
	_, cert := e.streamingNode("eu-1")
	s := e.openStream(&cert)
	start := time.Now()
	if reason := s.ended(4 * time.Second); reason != "silent" {
		t.Fatalf("close reason %q", reason)
	}
	if d := time.Since(start); d < fastTiming.StreamSilence-200*time.Millisecond {
		t.Fatalf("closed after %v, before the silence limit %v", d, fastTiming.StreamSilence)
	}
}

func TestRevocationClosesAnOpenStream(t *testing.T) {
	e := newEnvTiming(t, fastTiming)
	id, cert := e.streamingNode("eu-1")
	s := e.openStream(&cert)
	s.send(map[string]any{"type": "heartbeat", "nonce": "1", "agent_version": "0.1.0", "protocol_version": 1})
	s.next("heartbeat_receipt", 3*time.Second)
	if err := e.store.RevokeCertificate(testCtx(t), id); err != nil {
		t.Fatal(err)
	}
	e.queue(id, 1)
	for {
		select {
		case m, ok := <-s.lines:
			if !ok {
				t.Fatal("stream ended without a close line")
			}
			if m["type"] == "command" {
				t.Fatalf("a revoked node received a command: %v", m)
			}
			if m["type"] == "close" {
				if m["reason"] != "unauthorized" {
					t.Fatalf("close reason %v", m["reason"])
				}
				return
			}
		case <-time.After(3 * time.Second):
			t.Fatal("stream of a revoked node still open")
		}
	}
}

func TestStreamOutlivesTheServerReadAndWriteTimeouts(t *testing.T) {
	short := func(srv *http.Server) { srv.ReadTimeout, srv.WriteTimeout = time.Second, time.Second }
	e := newEnvTiming(t, fastTiming, short)
	id, cert := e.streamingNode("eu-1")
	s := e.openStream(&cert)
	for i := range 6 { // 3 s, three times the server timeouts
		s.send(map[string]any{"type": "heartbeat", "nonce": strings.Repeat("x", i+1), "agent_version": "0.1.0", "protocol_version": 1})
		s.next("heartbeat_receipt", 3*time.Second)
		time.Sleep(500 * time.Millisecond)
	}
	c := e.queue(id, 1)
	if got := s.next("command", 3*time.Second); got["command_id"] != c.ID {
		t.Fatalf("command after 3 s: %v", got)
	}
}

func TestStreamRefusesBadAndOversizedLines(t *testing.T) {
	e := newEnvTiming(t, fastTiming)
	_, cert := e.streamingNode("eu-1")
	for name, line := range map[string]string{
		"not JSON":      "not json",
		"unknown type":  `{"type":"shell","cmd":"id"}`,
		"unknown field": `{"type":"heartbeat","nonce":"1","agent_version":"0.1.0","protocol_version":1,"x":1}`,
		"no nonce":      `{"type":"heartbeat","agent_version":"0.1.0","protocol_version":1}`,
		// A valid heartbeat padded past the line limit: refused only for its size.
		"oversized": `{"type":"heartbeat",` + strings.Repeat(" ", 70000) + `"nonce":"1","agent_version":"0.1.0","protocol_version":1}`,
	} {
		s := e.openStream(&cert)
		// The panel may close the stream before reading an oversized line
		// to its end, so this write may fail; the close reason is checked.
		go func() { _, _ = s.body.Write([]byte(line + "\n")) }()
		if reason := s.ended(3 * time.Second); reason != "bad_message" {
			t.Fatalf("%s: close reason %q", name, reason)
		}
	}
}

func TestStreamAcknowledgementOfAnotherNodesCommandIsForbidden(t *testing.T) {
	e := newEnvTiming(t, fastTiming)
	a, certA := e.streamingNode("eu-1")
	_, certB := e.streamingNode("eu-2")
	c := e.queue(a, 1)
	sa := e.openStream(&certA)
	sa.next("command", 3*time.Second)
	sb := e.openStream(&certB)
	sb.send(map[string]any{"type": "ack", "command_id": c.ID, "seq": 1, "state": "applied"})
	if r := sb.next("ack_result", 3*time.Second); r["status"] != "forbidden" {
		t.Fatalf("b acknowledged a's command: %v", r)
	}
	if list, _ := e.cmds.List(testCtx(t), a, 0, 1000); list[0].State != commands.StateDelivered {
		t.Fatalf("a's command after b's ack: %+v", list[0])
	}
}

func TestStreamNeedsHTTP2(t *testing.T) {
	e := newEnvTiming(t, fastTiming)
	_, cert := e.streamingNode("eu-1")
	tc := &tls.Config{RootCAs: e.ca.Pool(), ServerName: "127.0.0.1", Certificates: []tls.Certificate{cert}, NextProtos: []string{"http/1.1"}}
	client := &http.Client{Transport: &http.Transport{TLSClientConfig: tc}, Timeout: 5 * time.Second}
	resp, err := client.Post("https://"+e.addr+"/v1/stream", "application/x-ndjson", strings.NewReader(""))
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.ProtoMajor != 1 || resp.StatusCode != http.StatusHTTPVersionNotSupported {
		t.Fatalf("stream over %s: %d", resp.Proto, resp.StatusCode)
	}
}

// The stream sends the same canonical payload bytes as polling (Codex review
// of PR #25 applies to every transport).
func TestStreamPayloadMatchesItsChecksum(t *testing.T) {
	e := newEnvTiming(t, fastTiming)
	id, cert := e.streamingNode("eu-1")
	queued, err := e.cmds.Enqueue(testCtx(t), id, commands.KindPing, json.RawMessage(`{"message":"<tag>&value>"}`), time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	s := e.openStream(&cert)
	line := s.next("command", 3*time.Second)
	var got struct {
		Payload  json.RawMessage `json:"payload"`
		Checksum string          `json:"checksum"`
	}
	if err := json.Unmarshal([]byte(line["_raw"].(string)), &got); err != nil {
		t.Fatal(err)
	}
	if string(got.Payload) != string(queued.Payload) || commands.Checksum(got.Payload) != got.Checksum {
		t.Fatalf("stream payload %s with checksum %s, stored %s", got.Payload, got.Checksum, queued.Payload)
	}
}
