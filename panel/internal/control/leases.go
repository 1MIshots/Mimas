package control

import (
	"net/http"

	"github.com/1mishots/mimas/panel/internal/accessstate"
	"github.com/1mishots/mimas/panel/internal/leases"
)

// issueLeases answers a node's AuthorizationLease requests (ADR-0013): the
// rights of its Access State at the versions it applied. The certificate
// and the control epoch are checked in the same transaction.
func (h *handler) issueLeases(w http.ResponseWriter, r *http.Request, nodeID string) {
	var in struct {
		NodeID         string           `json:"node_id"`
		EngineInstance string           `json:"engine_instance"`
		Rights         []leases.Request `json:"rights"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "leases", err)
		return
	}
	if !claims(w, in.NodeID, nodeID) {
		return
	}
	if in.EngineInstance != accessstate.InstanceName {
		reply(w, http.StatusNotFound, map[string]string{"error": "not_found", "message": "unknown engine instance"})
		return
	}
	out, err := h.leases.Issue(r.Context(), h.guard(r), nodeID, in.EngineInstance, in.Rights)
	if err != nil {
		h.fail(w, "leases", err)
		return
	}
	reply(w, http.StatusOK, out)
}
