package api

import (
	"net/http"

	"github.com/1mishots/mimas/panel/internal/alerts"
	"github.com/1mishots/mimas/panel/internal/page"
)

// listAlerts returns a page of the "needs attention" catalog (ТЗ §10.1;
// ADR-0026 п. 9) to every role's session: the open alerts by default, or
// those in ?state=acknowledged|resolved, in the order they first appeared.
func (h *handler) listAlerts(w http.ResponseWriter, r *http.Request) {
	pg, err := page.Parse(r.URL.Query())
	if err != nil {
		h.fail(w, "alerts", err)
		return
	}
	state := alerts.State(r.URL.Query().Get("state"))
	if state == "" {
		state = alerts.StateOpen
	}
	list, err := alerts.New(h.pool).List(r.Context(), state, pg.After, pg.Limit)
	if err != nil {
		h.fail(w, "alerts", err)
		return
	}
	if list == nil {
		list = []alerts.Entry{}
	}
	last := ""
	if len(list) > 0 {
		last = list[len(list)-1].ID
	}
	reply(w, http.StatusOK, map[string]any{"alerts": list, "next_after": page.Next(len(list), pg.Limit, last)})
}

// acknowledgeAlert marks an open alert as seen by the calling Administrator.
// The body names how many occurrences were seen: if the alert occurred
// again meanwhile, the answer is 409 alert_changed and it stays open.
func (h *handler) acknowledgeAlert(w http.ResponseWriter, r *http.Request) {
	var in struct {
		Occurrences int64 `json:"occurrences"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "acknowledge alert", err)
		return
	}
	p := principal(r)
	id := r.PathValue("id")
	if err := alerts.New(h.pool).Acknowledge(r.Context(), p.AdminID, id, in.Occurrences); err != nil {
		h.fail(w, "acknowledge alert", err)
		return
	}
	h.logger.Info("alert acknowledged", "alert_id", id, "by", p.Username)
	w.WriteHeader(http.StatusNoContent)
}
