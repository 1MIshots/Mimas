package api

import (
	"errors"
	"fmt"
	"net/http"
	"time"

	"github.com/1mishots/mimas/panel/internal/auth"
	"github.com/1mishots/mimas/panel/internal/nodes"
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
	list, err := h.nodes.List(r.Context())
	if err != nil {
		h.fail(w, "list nodes", err)
		return
	}
	out := make([]map[string]any, 0, len(list))
	for _, n := range list {
		out = append(out, nodeJSON(n))
	}
	reply(w, http.StatusOK, map[string]any{"nodes": out, "ca_fingerprint": h.nodes.CAFingerprint()})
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
