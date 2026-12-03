package api

import (
	"fmt"
	"net/http"
	"strconv"

	"github.com/1mishots/mimas/panel/internal/page"
)

// The admin reads select an integration in the path. Bot routes keep
// selecting it from the API token (ADR-0018, ADR-0026 п. 3).
func (h *handler) listAdminEntitlements(w http.ResponseWriter, r *http.Request) {
	pg, err := page.Parse(r.URL.Query())
	if err != nil {
		h.fail(w, "list admin entitlements", err)
		return
	}
	var after int64
	if pg.After != "" {
		after, err = strconv.ParseInt(pg.After, 10, 64)
		if err != nil || after < 0 {
			h.fail(w, "list admin entitlements", fmt.Errorf("%w: after must be a non-negative integer", page.ErrInvalid))
			return
		}
	}
	list, next, err := h.rights.List(r.Context(), r.PathValue("integration"), after, pg.Limit)
	if err != nil {
		h.fail(w, "list admin entitlements", err)
		return
	}
	out := make([]map[string]any, 0, len(list))
	for _, e := range list {
		out = append(out, entitlementJSON(e))
	}
	reply(w, http.StatusOK, map[string]any{"entitlements": out, "next_after": next})
}

func (h *handler) getAdminEntitlement(w http.ResponseWriter, r *http.Request) {
	e, err := h.rights.Get(r.Context(), r.PathValue("integration"), r.PathValue("external_id"))
	if err != nil {
		h.fail(w, "get admin entitlement", err)
		return
	}
	reply(w, http.StatusOK, map[string]any{"entitlement": entitlementJSON(e)})
}

func (h *handler) adminEntitlementUsage(w http.ResponseWriter, r *http.Request) {
	e, err := h.rights.Get(r.Context(), r.PathValue("integration"), r.PathValue("external_id"))
	if err != nil {
		h.fail(w, "admin entitlement usage", err)
		return
	}
	u, err := h.ledger.Report(r.Context(), e.ID)
	if err != nil {
		h.fail(w, "admin entitlement usage", err)
		return
	}
	reply(w, http.StatusOK, map[string]any{"external_id": e.ExternalID, "usage": u})
}
