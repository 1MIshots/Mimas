package control

import (
	"errors"
	"net/http"

	"github.com/1mishots/mimas/panel/internal/accessstate"
)

// Access State sync (ADR-0020): the node pulls by version and confirms what
// it applied. The certificate is re-checked inside each transaction.

type accessIn struct {
	NodeID         string `json:"node_id"`
	EngineInstance string `json:"engine_instance"`
	Seq            int64  `json:"seq"`
	Hash           string `json:"hash"`
}

func (h *handler) accessPull(w http.ResponseWriter, r *http.Request, nodeID string) {
	var in accessIn
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "access pull", err)
		return
	}
	if !claims(w, in.NodeID, nodeID) {
		return
	}
	out, err := h.access.Pull(r.Context(), h.guard(r), nodeID, in.EngineInstance, in.Seq, in.Hash)
	if err != nil {
		h.fail(w, "access pull", err)
		return
	}
	reply(w, http.StatusOK, out)
}

func (h *handler) accessApplied(w http.ResponseWriter, r *http.Request, nodeID string) {
	var in accessIn
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "access applied", err)
		return
	}
	if !claims(w, in.NodeID, nodeID) {
		return
	}
	err := h.access.Applied(r.Context(), h.guard(r), nodeID, in.EngineInstance, in.Seq, in.Hash)
	switch {
	case err == nil:
		reply(w, http.StatusOK, map[string]string{"status": "recorded"})
	case errors.Is(err, accessstate.ErrHashMismatch):
		reply(w, http.StatusConflict, map[string]string{"status": "hash_mismatch"})
	case errors.Is(err, accessstate.ErrStale):
		reply(w, http.StatusConflict, map[string]string{"status": "stale"})
	default:
		h.fail(w, "access applied", err)
	}
}
