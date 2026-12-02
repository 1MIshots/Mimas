package api

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strconv"
	"time"

	"github.com/1mishots/mimas/panel/internal/auth"
	"github.com/1mishots/mimas/panel/internal/commands"
	"github.com/1mishots/mimas/panel/internal/nodes"
	"github.com/1mishots/mimas/panel/internal/page"
)

var errControlOff = errors.New("the node control endpoint is not configured (settings: control)")

// administrator admits only an administrator session: nodes and their
// enrollment are not delegated to API tokens in A1.
func (h *handler) administrator(next func(http.ResponseWriter, *http.Request)) func(http.ResponseWriter, *http.Request) {
	return func(w http.ResponseWriter, r *http.Request) {
		if principal(r).Kind != auth.KindSession {
			h.fail(w, "nodes", auth.ErrForbidden)
			return
		}
		if h.nodes == nil {
			h.fail(w, "nodes", errControlOff)
			return
		}
		next(w, r)
	}
}

func nodeJSON(n nodes.Node) map[string]any {
	out := map[string]any{"id": n.ID, "name": n.Name, "created_at": n.CreatedAt.UTC(), "online": n.Online,
		"last_seen_at": n.LastSeenAt, "agent_version": n.AgentVersion, "protocol_version": n.ProtocolVersion, "certificate": nil}
	if n.Certificate != nil {
		out["certificate"] = map[string]any{"serial": n.Certificate.Serial, "issued_at": n.Certificate.IssuedAt.UTC(),
			"not_after": n.Certificate.NotAfter.UTC()}
	}
	return out
}

func (h *handler) createNode(w http.ResponseWriter, r *http.Request) {
	var in struct {
		Name string `json:"name"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "create node", err)
		return
	}
	n, err := h.nodes.CreateNode(r.Context(), in.Name)
	if err != nil {
		h.fail(w, "create node", err)
		return
	}
	h.logger.Info("node created", "node_id", n.ID, "name", n.Name, "by", principal(r).Username)
	reply(w, http.StatusCreated, nodeJSON(n))
}

func (h *handler) listNodes(w http.ResponseWriter, r *http.Request) {
	pg, err := page.Parse(r.URL.Query())
	if err != nil {
		h.fail(w, "list nodes", err)
		return
	}
	list, err := h.nodes.List(r.Context(), pg.After, pg.Limit)
	if err != nil {
		h.fail(w, "list nodes", err)
		return
	}
	out := make([]map[string]any, 0, len(list))
	for _, n := range list {
		out = append(out, nodeJSON(n))
	}
	last := ""
	if len(list) > 0 {
		last = list[len(list)-1].Name
	}
	reply(w, http.StatusOK, map[string]any{"nodes": out, "ca_fingerprint": h.nodes.CAFingerprint(),
		"next_after": page.Next(len(list), pg.Limit, last)})
}

func (h *handler) enrollmentToken(w http.ResponseWriter, r *http.Request) {
	var in struct {
		ExpiresIn string `json:"expires_in"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "enrollment token", err)
		return
	}
	ttl, err := time.ParseDuration(in.ExpiresIn)
	if err != nil {
		h.fail(w, "enrollment token", fmt.Errorf("%w: expires_in must be a duration such as 1h", nodes.ErrInvalid))
		return
	}
	id := r.PathValue("id")
	token, expires, err := h.nodes.IssueEnrollmentToken(r.Context(), id, ttl)
	if err != nil {
		h.fail(w, "enrollment token", err)
		return
	}
	h.logger.Info("enrollment token issued", "node_id", id, "by", principal(r).Username)
	reply(w, http.StatusCreated, map[string]any{"node_id": id, "token": token, "expires_at": expires.UTC(),
		"ca_fingerprint": h.nodes.CAFingerprint()})
}

func (h *handler) revokeNodeCertificate(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	if err := h.nodes.RevokeCertificate(r.Context(), id); err != nil {
		h.fail(w, "revoke node certificate", err)
		return
	}
	h.logger.Info("node certificate revoked", "node_id", id, "by", principal(r).Username)
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(http.StatusNoContent)
}

func commandJSON(c commands.Command) map[string]any {
	out := map[string]any{"id": c.ID, "seq": c.Seq, "kind": c.Kind, "payload": c.Payload, "checksum": c.Checksum,
		"created_at": c.CreatedAt.UTC(), "deadline": c.Deadline.UTC(), "state": c.State, "delivered_at": c.DeliveredAt,
		"delivery_count": c.DeliveryCount, "finished_at": c.FinishedAt, "reason": c.Reason, "blocked_reason": c.BlockedReason,
		"resolution": nil}
	// How a needs_check command got its outcome: the node's check or an
	// administrator's decision, never mixed up (ADR-0021 Н1).
	if r := c.Resolution; r != nil {
		out["resolution"] = map[string]any{"at": r.At.UTC(), "by_kind": r.ByKind, "by": r.By, "basis": r.Basis, "reason": r.Reason}
	}
	return out
}

// resolveCommand closes a command waiting for a check by hand (ADR-0021
// Н1): an administrator states the outcome, a reason and a basis. Nothing
// is run again and no right changes; the decision is audited as the
// administrator's.
func (h *handler) resolveCommand(w http.ResponseWriter, r *http.Request) {
	var in struct {
		Seq    int64  `json:"seq"`
		State  string `json:"state"`
		Reason string `json:"reason"`
		Basis  string `json:"basis"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "resolve command", err)
		return
	}
	id := r.PathValue("command_id")
	err := h.cmds.Resolve(r.Context(), r.PathValue("id"),
		commands.Resolution{CommandID: id, Seq: in.Seq, State: in.State, Basis: in.Basis, Reason: in.Reason})
	if err != nil {
		h.fail(w, "resolve command", err)
		return
	}
	list, err := h.cmds.List(r.Context(), r.PathValue("id"), in.Seq-1, 1)
	if err != nil || len(list) != 1 {
		h.fail(w, "resolve command", errors.Join(err, commands.ErrNotFound))
		return
	}
	h.logger.Info("command resolved by hand", "node_id", list[0].NodeID, "command_id", id, "state", in.State, "by", principal(r).Username)
	reply(w, http.StatusOK, commandJSON(list[0]))
}

func (h *handler) enqueueCommand(w http.ResponseWriter, r *http.Request) {
	var in struct {
		Kind       string          `json:"kind"`
		Payload    json.RawMessage `json:"payload"`
		DeadlineIn string          `json:"deadline_in"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "enqueue command", err)
		return
	}
	ttl, err := time.ParseDuration(in.DeadlineIn)
	if err != nil {
		h.fail(w, "enqueue command", fmt.Errorf("%w: deadline_in must be a duration such as 10m", commands.ErrInvalid))
		return
	}
	c, err := h.cmds.Enqueue(r.Context(), r.PathValue("id"), in.Kind, in.Payload, ttl)
	if err != nil {
		h.fail(w, "enqueue command", err)
		return
	}
	h.logger.Info("command queued", "node_id", c.NodeID, "command_id", c.ID, "seq", c.Seq, "kind", c.Kind, "by", principal(r).Username)
	reply(w, http.StatusCreated, commandJSON(c))
}

func (h *handler) listCommands(w http.ResponseWriter, r *http.Request) {
	pg, err := page.Parse(r.URL.Query())
	var after int64
	if err == nil && pg.After != "" {
		// A negative number is refused by the store.
		after, err = strconv.ParseInt(pg.After, 10, 64)
		if err != nil {
			err = fmt.Errorf("%w: after must be a command sequence number", page.ErrInvalid)
		}
	}
	if err != nil {
		h.fail(w, "list commands", err)
		return
	}
	list, err := h.cmds.List(r.Context(), r.PathValue("id"), after, pg.Limit)
	if err != nil {
		h.fail(w, "list commands", err)
		return
	}
	out := make([]map[string]any, 0, len(list))
	for _, c := range list {
		out = append(out, commandJSON(c))
	}
	last := ""
	if len(list) > 0 {
		last = strconv.FormatInt(list[len(list)-1].Seq, 10)
	}
	reply(w, http.StatusOK, map[string]any{"commands": out, "next_after": page.Next(len(list), pg.Limit, last)})
}

// nodeAccess shows the Access State of a node's engine instances and the
// state of every right on them (ADR-0011, ADR-0020): granted or denied since
// a version, and whether the node confirmed that version.
func (h *handler) nodeAccess(w http.ResponseWriter, r *http.Request) {
	pg, err := page.Parse(r.URL.Query())
	if err != nil {
		h.fail(w, "node access", err)
		return
	}
	list, err := h.access.Status(r.Context(), r.PathValue("id"), pg.After, pg.Limit)
	if err != nil {
		h.fail(w, "node access", err)
		return
	}
	// One engine instance per node in A1: the rights of it are the page.
	count, last := 0, ""
	for _, inst := range list {
		count += len(inst.Rights)
		if n := len(inst.Rights); n > 0 {
			last = inst.Rights[n-1].EntitlementID
		}
	}
	reply(w, http.StatusOK, map[string]any{"instances": list, "next_after": page.Next(count, pg.Limit, last)})
}
