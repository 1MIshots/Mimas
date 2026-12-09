package api

import (
	"errors"
	"fmt"
	"net/http"
	"strconv"
	"time"

	"github.com/1mishots/mimas/panel/internal/entitlements"
	"github.com/1mishots/mimas/panel/internal/page"
)

// Only an integration's API token reaches these routes (the route table): a
// right has one writing source (§7.2), and a token with an entitlements scope
// always names its integration (the database checks it).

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
	if err != nil {
		h.fail(w, "put entitlement", err)
		return
	}
	// Two separate parts (ADR-0018): "event" is the outcome stored for this
	// event and never changes; "current" is the right now. The status
	// follows the stored outcome, so a replay answers exactly as before.
	body := map[string]any{
		"event": map[string]any{"event_id": result.Event.EventID, "version": result.Event.Version,
			"outcome": string(result.Event.Outcome), "replay": result.Event.Replay},
		"current": entitlementJSON(result.Current),
	}
	if result.Event.Replay {
		w.Header().Set("Idempotent-Replay", "true")
	}
	switch result.Event.Outcome {
	case entitlements.OutcomeApplied:
		reply(w, http.StatusOK, body)
	case entitlements.OutcomeStale:
		reply(w, codeStaleVersion.Status, catalogued(w, body, codeStaleVersion, codeStaleVersion.EN))
	case entitlements.OutcomeUserMismatch:
		reply(w, codeUserMismatch.Status, catalogued(w, body, codeUserMismatch, codeUserMismatch.EN))
	default:
		h.fail(w, "put entitlement", errors.New("unknown outcome"))
	}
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
	limit := 100
	query := r.URL.Query()
	var err error
	if v := query.Get("limit"); v != "" {
		if limit, err = strconv.Atoi(v); err != nil {
			h.fail(w, "list entitlements", fmt.Errorf("%w: limit must be an integer", entitlements.ErrInvalid))
			return
		}
	}
	// The cursor is opaque to the bot: "<restore_id>:<change_seq>" (ADR-0024 п. 5).
	list, next, err := h.rights.Changes(r.Context(), principal(r).Integration, query.Get("after"), limit)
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

// entitlementUsage returns the confirmed usage of a right of the integration
// over all nodes (ADR-0012): up and down bytes, uncertain when a lost record
// left a tail whose bytes are unknown (never counted as free, §8.1), and a
// state that tells apart no reports, a confirmed zero, stale data and an
// uncertain tail, with the last report and the stale nodes.
func (h *handler) entitlementUsage(w http.ResponseWriter, r *http.Request) {
	e, err := h.rights.Get(r.Context(), principal(r).Integration, r.PathValue("external_id"))
	if err != nil {
		h.fail(w, "entitlement usage", err)
		return
	}
	u, err := h.ledger.Report(r.Context(), e.ID)
	if err != nil {
		h.fail(w, "entitlement usage", err)
		return
	}
	reply(w, http.StatusOK, map[string]any{"external_id": e.ExternalID, "usage": u})
}

// reconciliationStatus tells the bot whether the panel is in recovery mode,
// the restore_id its confirmations name, the phase and how many of its
// rights are left to reconcile (ADR-0024 п. 7а).
func (h *handler) reconciliationStatus(w http.ResponseWriter, r *http.Request) {
	st, err := h.rights.ReconcileStatus(r.Context(), principal(r).Integration)
	if err != nil {
		h.fail(w, "reconciliation status", err)
		return
	}
	reply(w, http.StatusOK, st)
}

// confirmRights answers each right the bot confirms: confirmed,
// update_required or conflict (ADR-0024 п. 7а).
func (h *handler) confirmRights(w http.ResponseWriter, r *http.Request) {
	var in struct {
		RestoreID string               `json:"restore_id"`
		Rights    []entitlements.Claim `json:"rights"`
	}
	if err := decodeUpTo(w, r, &in, maxConfirmBytes); err != nil {
		h.fail(w, "confirm rights", err)
		return
	}
	verdicts, err := h.rights.Confirm(r.Context(), principal(r).Integration, in.RestoreID, in.Rights)
	if err != nil {
		h.fail(w, "confirm rights", err)
		return
	}
	reply(w, http.StatusOK, map[string]any{"results": verdicts})
}

// completeReconciliation accepts the bot's "reconciliation complete" in
// phase 2 when every right of its integration that is not revoked is
// reconciled; otherwise 409 reconciliation_incomplete with their number
// and the first of them.
func (h *handler) completeReconciliation(w http.ResponseWriter, r *http.Request) {
	var in struct {
		RestoreID string `json:"restore_id"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "complete reconciliation", err)
		return
	}
	err := h.rights.Complete(r.Context(), principal(r).Integration, in.RestoreID)
	var incomplete *entitlements.IncompleteError
	if errors.As(err, &incomplete) {
		reply(w, codeReconcileIncomplete.Status, catalogued(w, map[string]any{"unreconciled": incomplete.Count, "rights": incomplete.First},
			codeReconcileIncomplete, incomplete.Error()))
		return
	}
	if err != nil {
		h.fail(w, "complete reconciliation", err)
		return
	}
	reply(w, http.StatusOK, map[string]any{"completed": true})
}

// pendingRights lists the rights of every integration left to reconcile in
// the current restore (ADR-0024 п. 7а), for an Administrator to confirm by
// hand when the bot cannot.
func (h *handler) pendingRights(w http.ResponseWriter, r *http.Request) {
	pg, err := page.Parse(r.URL.Query())
	if err != nil {
		h.fail(w, "unreconciled rights", err)
		return
	}
	list, total, err := h.rights.Pending(r.Context(), pg.After, pg.Limit)
	if err != nil {
		h.fail(w, "unreconciled rights", err)
		return
	}
	if list == nil {
		list = []entitlements.PendingRight{}
	}
	last := ""
	if len(list) > 0 {
		last = list[len(list)-1].ID
	}
	reply(w, http.StatusOK, map[string]any{"rights": list, "unreconciled": total, "next_after": page.Next(len(list), pg.Limit, last)})
}

// confirmRightByHand: an Administrator confirms one right, at the version
// seen, with a reason (ADR-0024 п. 7). There is no confirmation of all
// rights at once.
func (h *handler) confirmRightByHand(w http.ResponseWriter, r *http.Request) {
	var in struct {
		Version int64  `json:"version"`
		Reason  string `json:"reason"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "confirm a right by hand", err)
		return
	}
	already, err := h.rights.ConfirmByHand(r.Context(), r.PathValue("id"), in.Version, in.Reason)
	if err != nil {
		h.fail(w, "confirm a right by hand", err)
		return
	}
	reply(w, http.StatusOK, map[string]any{"confirmed": true, "already": already})
}
