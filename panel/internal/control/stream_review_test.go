package control

import (
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/commands"
)

// Regression tests from the Codex review of PR #26 (2026-11-30), moved here
// unchanged except for formatting.

// A long tick isolates input handling from the periodic revocation check.
// Revocation is committed before the client sends the final result.
func TestReviewRevokedStreamCannotFinalizeACommand(t *testing.T) {
	e := newEnvTiming(t, Timing{StreamTick: time.Hour, StreamSilence: time.Hour})
	id, cert := e.streamingNode("review-revoked")
	command := e.queue(id, 1)
	s := e.openStream(&cert)
	s.next("command", 3*time.Second)
	if err := e.store.RevokeCertificate(testCtx(t), id); err != nil {
		t.Fatal(err)
	}
	s.send(map[string]any{"type": "ack", "command_id": command.ID, "seq": command.Seq, "state": "applied"})
	reason := s.ended(3 * time.Second)
	stored, err := e.cmds.List(testCtx(t), id, 0, 1000)
	if err != nil || len(stored) != 1 {
		t.Fatalf("read command: %v, %d rows", err, len(stored))
	}
	if stored[0].State != commands.StateDelivered {
		t.Fatalf("ACK sent after committed certificate revocation changed command to %s; close reason=%q", stored[0].State, reason)
	}
	if reason != "unauthorized" {
		t.Fatalf("revoked stream close reason %q", reason)
	}
}

// The silence allowance is 30 seconds. A successful write must not leave a
// 10-second timer that resets an otherwise valid HTTP/2 stream while idle.
func TestReviewSuccessfulWriteDoesNotShortenStreamSilence(t *testing.T) {
	e := newEnvTiming(t, DefaultTiming)
	_, cert := e.streamingNode("review-idle")
	s := e.openStream(&cert)
	heartbeat := func(nonce string) {
		s.send(map[string]any{"type": "heartbeat", "nonce": nonce, "agent_version": "review", "protocol_version": 1})
	}
	heartbeat("first")
	s.next("heartbeat_receipt", 3*time.Second)
	start := time.Now()
	limit := time.NewTimer(writeTimeout + time.Second)
	defer limit.Stop()
	for {
		select {
		case message, open := <-s.lines:
			if !open {
				t.Fatalf("stream ended after %v of valid idle time; configured silence=%v", time.Since(start), DefaultTiming.StreamSilence)
			}
			if message["type"] == "close" {
				t.Fatalf("stream closed early: %v", message)
			}
		case <-limit.C:
			heartbeat("second")
			receipt := s.next("heartbeat_receipt", 3*time.Second)
			if receipt["nonce"] != "second" {
				t.Fatalf("receipt: %v", receipt)
			}
			return
		}
	}
}
