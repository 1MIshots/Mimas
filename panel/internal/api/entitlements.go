package api

import (
	"errors"
	"fmt"
	"net/http"
	"strconv"
	"time"

	"github.com/1mishots/mimas/panel/internal/auth"
	"github.com/1mishots/mimas/panel/internal/entitlements"
)

// integration lets only an integration's API token through: a right has one
// writing source (§7.2), so an administrator session does not act for one.
func (h *handler) integration(next func(http.ResponseWriter, *http.Request)) func(http.ResponseWriter, *http.Request) {
	return func(w http.ResponseWriter, r *http.Request) {
		if p := principal(r); p.Kind != auth.KindAPI || p.Integration == "" {
			h.fail(w, "integration", auth.ErrForbidden)
			return
		}
		next(w, r)
	}
}

func entitlementJSON(e entitlements.Entitlement) map[string]any {
	var until *string
	if e.ValidUntil != nil {
		v := e.ValidUntil.UTC().Format(time.RFC3339Nano)
		until = &v
	}
	return map[string]any{"external_id": e.ExternalID, "user_handle": e.UserHandle, "version": e.Version,
		"state": e.State, "effective": e.Effective, "valid_until": until, "quota_bytes": e.QuotaBytes,
		"change_seq": e.ChangeSeq, "updated_at": e.UpdatedAt.UTC()}
}

func (h *handler) putEntitlement(w http.ResponseWriter, r *http.Request) {
	var in struct {
		EventID    string     `json:"event_id"`
		Version    int64      `json:"version"`
		UserHandle string     `json:"user_handle"`
		State      string     `json:"state"`
		ValidUntil *time.Time `json:"valid_until"`
		QuotaBytes *int64     `json:"quota_bytes"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "put entitlement", err)
		return
	}
	result, err := h.rights.Apply(r.Context(), entitlements.Event{Integration: principal(r).Integration,
		ExternalID: r.PathValue("external_id"), EventID: in.EventID, Version: in.Version, UserHandle: in.UserHandle,
		State: in.State, ValidUntil: in.ValidUntil, QuotaBytes: in.QuotaBytes})
	var stale *entitlements.StaleError
	if errors.As(err, &stale) {
		reply(w, http.StatusConflict, map[string]any{"error": "stale_version", "message": err.Error(), "current_version": stale.Current})
		return
	}
	if err != nil {
		h.fail(w, "put entitlement", err)
		return
	}
	if result.Replay {
		w.Header().Set("Idempotent-Replay", "true")
	}
	reply(w, http.StatusOK, map[string]any{"entitlement": entitlementJSON(result.Entitlement)})
}

func (h *handler) getEntitlement(w http.ResponseWriter, r *http.Request) {
	e, err := h.rights.Get(r.Context(), principal(r).Integration, r.PathValue("external_id"))
	if err != nil {
		h.fail(w, "get entitlement", err)
		return
	}
	reply(w, http.StatusOK, map[string]any{"entitlement": entitlementJSON(e)})
}

func (h *handler) listEntitlements(w http.ResponseWriter, r *http.Request) {
	after, limit := int64(0), 100
	query := r.URL.Query()
	var err error
	if v := query.Get("after"); v != "" {
		if after, err = strconv.ParseInt(v, 10, 64); err != nil || after < 0 {
			h.fail(w, "list entitlements", fmt.Errorf("%w: after must be a non-negative integer", entitlements.ErrInvalid))
			return
		}
	}
	if v := query.Get("limit"); v != "" {
		if limit, err = strconv.Atoi(v); err != nil {
			h.fail(w, "list entitlements", fmt.Errorf("%w: limit must be an integer", entitlements.ErrInvalid))
			return
		}
	}
	list, next, err := h.rights.List(r.Context(), principal(r).Integration, after, limit)
	if err != nil {
		h.fail(w, "list entitlements", err)
		return
	}
	out := make([]map[string]any, 0, len(list))
	for _, e := range list {
		out = append(out, entitlementJSON(e))
	}
	reply(w, http.StatusOK, map[string]any{"entitlements": out, "next_after": next})
}
