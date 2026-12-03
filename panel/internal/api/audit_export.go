package api

import (
	"fmt"
	"net/http"
	"net/url"
	"strconv"

	"github.com/1mishots/mimas/panel/internal/audit"
	"github.com/1mishots/mimas/panel/internal/page"
)

// exportAudit is a POST so the route's cookie CSRF protection applies to
// an operation that appends its own audit event. Credentials and confirmation
// are checked by the route table before this handler runs.
func (h *handler) exportAudit(w http.ResponseWriter, r *http.Request) {
	q, err := url.ParseQuery(r.URL.RawQuery)
	if err != nil {
		h.fail(w, "audit export", fmt.Errorf("%w: invalid export query", page.ErrInvalid))
		return
	}
	for name, values := range q {
		switch name {
		case "limit", "after", "through", "action", "target_id":
			if len(values) == 1 {
				continue
			}
		}
		h.fail(w, "audit export", fmt.Errorf("%w: unknown or repeated export parameter", page.ErrInvalid))
		return
	}
	pg, err := page.Parse(q)
	if err != nil {
		h.fail(w, "audit export", err)
		return
	}
	var after int64
	if pg.After != "" {
		after, err = auditCursor("after", pg.After)
		if err != nil {
			h.fail(w, "audit export", err)
			return
		}
	}
	var through *int64
	if q.Has("through") {
		id, err := auditCursor("through", q.Get("through"))
		if err != nil {
			h.fail(w, "audit export", err)
			return
		}
		through = &id
	}

	f := audit.Filter{Action: q.Get("action"), TargetID: q.Get("target_id")}
	out, err := audit.New(h.pool).Export(r.Context(), f, after, through, pg.Limit)
	if err != nil {
		h.fail(w, "audit export", err)
		return
	}
	w.Header().Set("Content-Type", "application/x-ndjson")
	w.Header().Set("Content-Disposition", `attachment; filename="mimas-audit.ndjson"`)
	w.Header().Set("Content-Length", strconv.Itoa(len(out.Data)))
	w.Header().Set("X-Mimas-Audit-Through", strconv.FormatInt(out.Through, 10))
	if out.NextAfter != 0 {
		w.Header().Set("X-Mimas-Next-After", strconv.FormatInt(out.NextAfter, 10))
	}
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write(out.Data)
}

func auditCursor(name, raw string) (int64, error) {
	id, err := strconv.ParseInt(raw, 10, 64)
	if err != nil || id < 0 {
		return 0, fmt.Errorf("%w: %s must be a non-negative audit id", page.ErrInvalid, name)
	}
	return id, nil
}
