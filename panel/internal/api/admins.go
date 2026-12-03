package api

import (
	"net/http"

	"github.com/1mishots/mimas/panel/internal/auth"
)

// Administrator accounts and roles (ADR-0023, A2 step 3). Who may call
// these routes is decided only by the route table; changes are dangerous
// operations and need a fresh TOTP confirmation.

func adminJSON(a auth.AdminInfo) map[string]any {
	var disabled any
	if a.DisabledAt != nil {
		disabled = a.DisabledAt.UTC()
	}
	return map[string]any{"id": a.ID, "username": a.Username, "role": string(a.Role), "created_at": a.CreatedAt.UTC(),
		"disabled_at": disabled}
}

func (h *handler) listAdmins(w http.ResponseWriter, r *http.Request) {
	list, err := h.svc.ListAdmins(r.Context())
	if err != nil {
		h.fail(w, "list admins", err)
		return
	}
	out := make([]map[string]any, 0, len(list))
	for _, a := range list {
		out = append(out, adminJSON(a))
	}
	reply(w, http.StatusOK, map[string]any{"admins": out})
}

func (h *handler) createAdmin(w http.ResponseWriter, r *http.Request) {
	var in struct {
		Username string `json:"username"`
		Password string `json:"password"`
		Role     string `json:"role"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "create admin", err)
		return
	}
	admin, err := h.svc.CreateAdmin(r.Context(), in.Username, in.Password, auth.Role(in.Role))
	if err != nil {
		h.fail(w, "create admin", err)
		return
	}
	h.logger.Info("administrator account created", "admin_id", admin.ID, "role", in.Role, "by", principal(r).Username)
	reply(w, http.StatusCreated, map[string]any{"id": admin.ID, "username": admin.Username, "role": in.Role})
}

func (h *handler) updateAdmin(w http.ResponseWriter, r *http.Request) {
	var in struct {
		Role     *string `json:"role"`
		Disabled *bool   `json:"disabled"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "update admin", err)
		return
	}
	change := auth.AdminChange{Disabled: in.Disabled}
	if in.Role != nil {
		role := auth.Role(*in.Role)
		change.Role = &role
	}
	id := r.PathValue("id")
	if err := h.svc.UpdateAdmin(r.Context(), id, change); err != nil {
		h.fail(w, "update admin", err)
		return
	}
	h.logger.Info("administrator account changed", "admin_id", id, "by", principal(r).Username)
	w.WriteHeader(http.StatusNoContent)
}

func (h *handler) changePassword(w http.ResponseWriter, r *http.Request) {
	var in struct {
		Current string `json:"current_password"`
		New     string `json:"new_password"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "change password", err)
		return
	}
	if err := h.svc.ChangePassword(r.Context(), principal(r), in.Current, in.New); err != nil {
		h.fail(w, "change password", err)
		return
	}
	w.WriteHeader(http.StatusNoContent)
}
