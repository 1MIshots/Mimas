package control

import (
	"bufio"
	"context"
	"crypto/tls"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/commands"
)

// Codex review of PR #26 (2026-11-30): a deadline limits each write and
// flush on the stream, and is lifted after a successful one; silence is
// bounded separately. A client that stops reading is still cut off.

// shortWrite bounds a write by 500 ms; the silence limit is far away.
var shortWrite = Timing{StreamTick: 100 * time.Millisecond, StreamSilence: 10 * time.Second, StreamWrite: 500 * time.Millisecond}

func shortServerTimeouts(srv *http.Server) {
	srv.ReadTimeout, srv.WriteTimeout, srv.IdleTimeout = time.Second, time.Second, time.Second
}

// A stream with no traffic at all after the headers outlives the write
// deadline and the server's own write timeout.
func TestAnIdleStreamOutlivesTheWriteDeadline(t *testing.T) {
	e := newEnvTiming(t, shortWrite, shortServerTimeouts)
	_, cert := e.streamingNode("idle")
	// The node confirms its Access State first, so the stream has nothing to
	// announce (step 6) and writes nothing after the headers.
	c := e.client(&cert, 0)
	status, snap := e.post(c, "/v1/access/pull", map[string]any{"engine_instance": "xray", "seq": 0})
	if status != 200 {
		t.Fatalf("pull: %d %v", status, snap)
	}
	if status, out := e.post(c, "/v1/access/applied", map[string]any{"engine_instance": "xray", "seq": snap["seq"], "hash": snap["hash"]}); status != 200 {
		t.Fatalf("applied: %d %v", status, out)
	}
	s := e.openStream(&cert)
	idle := time.After(2500 * time.Millisecond)
	for waiting := true; waiting; {
		select {
		case m, open := <-s.lines:
			if !open || m["type"] == "close" {
				t.Fatalf("idle stream ended: %v", m)
			}
		case <-idle:
			waiting = false
		}
	}
	s.send(map[string]any{"type": "heartbeat", "nonce": "after-idle", "agent_version": "0.1.0", "protocol_version": 1})
	if got := s.next("heartbeat_receipt", 3*time.Second); got["nonce"] != "after-idle" {
		t.Fatalf("receipt: %v", got)
	}
}

// A client that stops reading: the panel's write blocks on HTTP/2 flow
// control, and the write deadline ends the stream.
func TestAClientThatStopsReadingIsCutOff(t *testing.T) {
	e := newEnvTiming(t, shortWrite)
	id, cert := e.streamingNode("stalled")
	for range 6 {
		e.queue(id, 8000) // about 8 KB each, far beyond a 1 KB receive window
	}
	pr, pw := io.Pipe()
	defer pw.Close()
	req, err := http.NewRequest("POST", "https://"+e.addr+"/v1/stream", pr)
	if err != nil {
		t.Fatal(err)
	}
	tc := &tls.Config{RootCAs: e.ca.Pool(), ServerName: "127.0.0.1", Certificates: []tls.Certificate{cert}}
	transport := &http.Transport{TLSClientConfig: tc, ForceAttemptHTTP2: true,
		HTTP2: &http.HTTP2Config{MaxReceiveBufferPerStream: 1 << 10}}
	defer transport.CloseIdleConnections()
	resp, err := (&http.Client{Transport: transport}).Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if resp.ProtoMajor != 2 {
		t.Fatalf("stream over %s", resp.Proto)
	}
	time.Sleep(2 * time.Second) // read nothing for four write deadlines

	// Now read: a stream that was cut off ends with an error before all the
	// commands arrive; a stream still blocked in a write would resume and
	// keep going.
	ended := make(chan error, 1)
	commandsRead := 0
	go func() {
		reader := bufio.NewReaderSize(resp.Body, 1<<16)
		for {
			line, err := reader.ReadString('\n')
			if strings.Contains(line, `"type":"command"`) {
				commandsRead++
			}
			if err != nil {
				ended <- err
				return
			}
		}
	}()
	select {
	case err := <-ended:
		if err == io.EOF {
			t.Fatal("the stream ended normally; expected a reset after the write deadline")
		}
		if commandsRead >= 6 {
			t.Fatalf("all %d commands arrived; the write was not cut off", commandsRead)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("a client that stopped reading kept its stream open")
	}

	// Nothing was acknowledged, so a new stream delivers the commands again.
	stored, err := e.cmds.List(context.Background(), id, 0, 1000)
	if err != nil {
		t.Fatal(err)
	}
	for _, c := range stored {
		if c.State == commands.StateApplied {
			t.Fatalf("command %d finished without an acknowledgement", c.Seq)
		}
	}
}
