package control

import (
	"errors"
	"net/http"

	"github.com/1mishots/mimas/panel/internal/usage"
)

// Usage delivery (ADR-0012, step 7): the node sends its pending batches and
// drops those up to acked_seq, which is answered only after the transaction
// committed. The certificate is re-checked inside it.
func (h *handler) deliverUsage(w http.ResponseWriter, r *http.Request, nodeID string) {
	var in struct {
		NodeID  string        `json:"node_id"`
		Batches []usage.Batch `json:"batches"`
		// Collected: the node's latest successful reading of its engine
		// counters and its last batch (ADR-0021 У1); absent without one.
		Collected *usage.Collection `json:"collected"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "usage", err)
		return
	}
	if !claims(w, in.NodeID, nodeID) {
		return
	}
	acked, err := h.usage.IngestCollected(r.Context(), h.guard(r), nodeID, in.Batches, in.Collected)
	switch {
	case err == nil:
		reply(w, http.StatusOK, map[string]any{"acked_seq": acked})
	case errors.Is(err, usage.ErrConflict):
		h.logger.Warn("usage batch conflict", "node_id", nodeID)
		reply(w, http.StatusConflict, map[string]string{"error": "conflict", "message": err.Error()})
	case errors.Is(err, usage.ErrChain):
		h.logger.Warn("usage chain mismatch", "node_id", nodeID)
		reply(w, http.StatusConflict, map[string]string{"error": "chain_mismatch", "message": err.Error()})
	case errors.Is(err, usage.ErrForeignRight):
		reply(w, http.StatusForbidden, map[string]string{"error": "foreign_right", "message": err.Error()})
	default:
		h.fail(w, "usage", err)
	}
}
