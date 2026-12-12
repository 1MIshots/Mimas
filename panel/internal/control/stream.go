package control

import (
	"bufio"
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"slices"
	"time"

	"github.com/1mishots/mimas/panel/internal/commands"
	"github.com/1mishots/mimas/panel/internal/nodes"
	"github.com/1mishots/mimas/panel/internal/recovery"
)

// The HTTP/2 stream (ADR-0007, step 5c): one long POST whose request and
// response bodies are NDJSON, one JSON object per line.
//
//	node  -> panel: {"type":"heartbeat","nonce","agent_version","protocol_version"}
//	                {"type":"ack","command_id","seq","state","reason"}
//	                {"type":"reconcile","command_id","seq","state","basis","reason"}
//	panel -> node:  {"type":"command", ...same fields as polling...}
//	                {"type":"ack_result","command_id","status"}
//	                {"type":"reconcile_result","command_id","status"}
//	                {"type":"floor","control_epoch","floor","needs_check":[{"command_id","seq"}]}  (when either changes)
//	                {"type":"heartbeat_receipt","nonce","server_time"}
//	                {"type":"blocked","seq","reason"}
//	                {"type":"epoch_advance","epoch_advance"}  (phase 2 of recovery mode, before close epoch_behind)
//	                {"type":"close","reason"}  (unauthorized, silent, bad_message, closed)
//
// The queue is the same as for polling; commands already sent on this
// stream are not sent again on it. A new stream or a poll redelivers what is
// not acknowledged.

const (
	maxStreamLine = 64 << 10
	maxNonce      = 64
	writeTimeout  = 10 * time.Second
)

type streamIn struct {
	Type            string `json:"type"`
	Nonce           string `json:"nonce"`
	AgentVersion    string `json:"agent_version"`
	ProtocolVersion int    `json:"protocol_version"`
	CommandID       string `json:"command_id"`
	Seq             int64  `json:"seq"`
	State           string `json:"state"`
	Basis           string `json:"basis"`
	Reason          string `json:"reason"`
}

func (h *handler) stream(w http.ResponseWriter, r *http.Request, nodeID string) {
	if r.ProtoMajor != 2 {
		reply(w, http.StatusHTTPVersionNotSupported, map[string]string{"error": "http2_required"})
		return
	}
	// Every change made for a message of this stream re-checks the
	// certificate in its own transaction: a revocation that has committed
	// stops the next change, not only the next delivery.
	guard := h.guard(r)
	ctx := r.Context()
	rc := http.NewResponseController(w)
	encoder := json.NewEncoder(w)
	encoder.SetEscapeHTML(false) // command payloads keep their checksummed bytes
	// The server's read and write timeouts bound ordinary requests; a stream
	// is bounded by the silence limit and by a deadline on each write and
	// flush, lifted once it succeeds (Codex review of PR #26: a deadline
	// left behind reset an idle, healthy stream). A client that stops
	// reading blocks the write on flow control until the deadline.
	write := func(v any) bool {
		_ = rc.SetWriteDeadline(time.Now().Add(h.timing.StreamWrite))
		if v != nil && encoder.Encode(v) != nil {
			return false
		}
		if rc.Flush() != nil {
			return false
		}
		return rc.SetWriteDeadline(time.Time{}) == nil
	}
	_ = rc.SetReadDeadline(time.Time{})
	w.Header().Set("Content-Type", "application/x-ndjson")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(http.StatusOK)
	if !write(nil) { // the headers
		return
	}
	end := func(reason string) { write(map[string]any{"type": "close", "reason": reason}) }

	incoming := make(chan streamIn)
	failed := make(chan error, 1)
	go func() {
		reader := bufio.NewReaderSize(r.Body, maxStreamLine)
		for {
			line, err := reader.ReadSlice('\n')
			if err != nil {
				if errors.Is(err, bufio.ErrBufferFull) {
					err = errBadJSON
				}
				failed <- err
				return
			}
			var m streamIn
			decoder := json.NewDecoder(bytes.NewReader(line))
			decoder.DisallowUnknownFields()
			if decoder.Decode(&m) != nil || decoder.More() {
				failed <- errBadJSON
				return
			}
			select {
			case incoming <- m:
			case <-ctx.Done():
				return
			}
		}
	}()

	// sent holds the commands sent on this stream that are still open; it
	// is cut to the open window on every delivery, so it stays within
	// commands.Window however long the stream lives.
	var sent []string
	lastBlocked := int64(-1)
	// The floor and the commands waiting for a check last sent (ADR-0021).
	lastFloor, lastChecks := int64(-1), ""
	// notified: the Access State version last announced per instance; the
	// node pulls the change itself (ADR-0020).
	notified := map[string]int64{}
	// refused turns an error of a guarded change into the close reason.
	refused := func(operation string, err error) string {
		if errors.Is(err, nodes.ErrUnauthorized) {
			return "unauthorized"
		}
		if errors.Is(err, nodes.ErrEpochBehind) {
			// In phase 2 of recovery mode the node gets the accepted
			// EpochAdvance before the stream closes (A2 step 9д).
			signed, perr := h.store.PendingAdvance(ctx, nodeID)
			if perr != nil {
				h.logger.Error("stream epoch advance failed", "node_id", nodeID)
				return "internal_error"
			}
			if signed != "" {
				write(map[string]any{"type": "epoch_advance", "epoch_advance": signed})
			}
		}
		if errors.Is(err, nodes.ErrEpochAhead) || errors.Is(err, nodes.ErrEpochBehind) {
			return epochError(err)
		}
		if errors.Is(err, recovery.ErrActive) {
			return "recovery_mode"
		}
		h.logger.Error("stream "+operation+" failed", "node_id", nodeID)
		return "internal_error"
	}
	// deliver re-checks the certificate in the delivery transaction, then
	// sends what the queue has that this stream has not sent yet.
	deliver := func() (string, bool) {
		d, err := h.cmds.Deliver(ctx, guard, nodeID, sent)
		if err != nil {
			return refused("delivery", err), true
		}
		sent = slices.DeleteFunc(sent, func(id string) bool { return !slices.Contains(d.Open, id) })
		delivered, blocked := d.Commands, d.Blocked
		for _, c := range delivered {
			line := commandWire(c)
			line["type"] = "command"
			line["control_epoch"] = d.Epoch
			if !write(line) {
				return "", false
			}
			sent = append(sent, c.ID)
		}
		switch {
		case blocked == nil:
			lastBlocked = -1
		case blocked.Seq != lastBlocked:
			if !write(map[string]any{"type": "blocked", "seq": blocked.Seq, "reason": blocked.Reason}) {
				return "", false
			}
			lastBlocked = blocked.Seq
		}
		checks := fmt.Sprint(d.NeedsCheck)
		if d.Floor != lastFloor || checks != lastChecks {
			if !write(map[string]any{"type": "floor", "control_epoch": d.Epoch, "floor": d.Floor, "needs_check": pendingWire(d.NeedsCheck)}) {
				return "", false
			}
			lastFloor, lastChecks = d.Floor, checks
		}
		behind, err := h.access.Behind(ctx, nodeID)
		if err != nil {
			return refused("access", err), true
		}
		for name, seq := range behind {
			if notified[name] == seq {
				continue
			}
			if !write(map[string]any{"type": "access", "engine_instance": name, "seq": seq}) {
				return "", false
			}
			notified[name] = seq
		}
		return "", true
	}
	finish := func(reason string, open bool) bool {
		if reason != "" {
			end(reason)
			return true
		}
		return !open
	}
	if reason, open := deliver(); finish(reason, open) {
		return
	}
	ticker := time.NewTicker(h.timing.StreamTick)
	defer ticker.Stop()
	lastHeard := time.Now()
	for {
		select {
		case <-ctx.Done():
			return
		case err := <-failed:
			if errors.Is(err, io.EOF) {
				end("closed")
			} else {
				end("bad_message")
			}
			return
		case m := <-incoming:
			lastHeard = time.Now()
			switch m.Type {
			case "heartbeat":
				if m.Nonce == "" || len(m.Nonce) > maxNonce || !slices.Contains(supported, m.ProtocolVersion) || m.CommandID != "" || m.State != "" || m.Basis != "" {
					end("bad_message")
					return
				}
				if err := h.store.HeartbeatAs(ctx, guard, nodeID, m.AgentVersion, m.ProtocolVersion); err != nil {
					if errors.Is(err, nodes.ErrUnauthorized) {
						end("unauthorized")
					} else {
						end("bad_message")
					}
					return
				}
				if !write(map[string]any{"type": "heartbeat_receipt", "nonce": m.Nonce, "server_time": time.Now().UTC()}) {
					return
				}
			case "reconcile":
				err := h.cmds.Reconcile(ctx, guard, nodeID,
					commands.Resolution{CommandID: m.CommandID, Seq: m.Seq, State: m.State, Basis: m.Basis, Reason: m.Reason})
				status, ok := ackStatus(err)
				if !ok {
					end(refused("reconcile", err))
					return
				}
				if !write(map[string]any{"type": "reconcile_result", "command_id": m.CommandID, "status": status}) {
					return
				}
				if reason, open := deliver(); finish(reason, open) {
					return
				}
			case "ack":
				if m.Basis != "" {
					end("bad_message")
					return
				}
				err := h.cmds.AckAs(ctx, guard, nodeID, ackOf(m))
				status, ok := ackStatus(err)
				if !ok {
					end(refused("ack", err))
					return
				}
				if !write(map[string]any{"type": "ack_result", "command_id": m.CommandID, "status": status}) {
					return
				}
				if reason, open := deliver(); finish(reason, open) { // the window may have moved
					return
				}
			default:
				end("bad_message")
				return
			}
		case <-ticker.C:
			if time.Since(lastHeard) > h.timing.StreamSilence {
				end("silent")
				return
			}
			if reason, open := deliver(); finish(reason, open) {
				return
			}
		}
	}
}

func ackOf(m streamIn) commands.Ack {
	return commands.Ack{CommandID: m.CommandID, Seq: m.Seq, State: m.State, Reason: m.Reason}
}
