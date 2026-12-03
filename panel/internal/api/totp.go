package api

import (
	"net/http"

	"github.com/1mishots/mimas/panel/internal/auth"
)

// ADR-0023 п.6–12, 16 (A2 step 4): the second factor of a login, enabling
// TOTP, recovery codes and the confirmation of dangerous operations. The
// seed, the codes and the recovery codes travel only in request and reply
// bodies; nothing here logs or audits them.

// newSessionReply issues the session that replaces the caller's restricted
// one, the same way the caller's came: a Bearer token in the body, or a new
// cookie with its new CSRF token.
func newSessionReply(w http.ResponseWriter, p auth.Principal, session auth.Session) map[string]any {
	if p.Transport == auth.TransportCookie {
		setSessionCookie(w, session.Token)
	}
	return sessionReply(session, p.Transport)
}

func (h *handler) secondFactor(w http.ResponseWriter, r *http.Request) {
	var in struct {
		Code         string `json:"code"`
		RecoveryCode string `json:"recovery_code"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "second factor", err)
		return
	}
	p := principal(r)
	session, err := h.svc.SecondFactor(r.Context(), p, in.Code, in.RecoveryCode)
	if err != nil {
		h.fail(w, "second factor", err)
		return
	}
	h.logger.Info("login finished", "username", p.Username, "stage", string(session.Stage))
	reply(w, http.StatusCreated, newSessionReply(w, p, session))
}

func (h *handler) confirmSession(w http.ResponseWriter, r *http.Request) {
	var in struct {
		Code string `json:"code"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "confirm", err)
		return
	}
	until, err := h.svc.Confirm(r.Context(), principal(r), in.Code)
	if err != nil {
		h.fail(w, "confirm", err)
		return
	}
	reply(w, http.StatusOK, map[string]any{"confirmed_until": until.UTC()})
}

func (h *handler) totpStatus(w http.ResponseWriter, r *http.Request) {
	enabled, left, err := h.svc.TOTPStatus(r.Context(), principal(r))
	if err != nil {
		h.fail(w, "totp status", err)
		return
	}
	reply(w, http.StatusOK, map[string]any{"enabled": enabled, "recovery_codes_left": left})
}

// startEnrollment shows a new seed once: the key for manual entry and the
// otpauth link (a QR code of it is the UI's, ADR-0022).
func (h *handler) startEnrollment(w http.ResponseWriter, r *http.Request) {
	e, err := h.svc.StartEnrollment(r.Context(), principal(r))
	if err != nil {
		h.fail(w, "totp enrollment", err)
		return
	}
	reply(w, http.StatusCreated, map[string]any{"secret": e.Key, "otpauth_uri": e.URI, "expires_at": e.ExpiresAt.UTC()})
}

func (h *handler) confirmEnrollment(w http.ResponseWriter, r *http.Request) {
	var in struct {
		Code string `json:"code"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "totp enrollment", err)
		return
	}
	p := principal(r)
	result, err := h.svc.ConfirmEnrollment(r.Context(), p, in.Code)
	if err != nil {
		h.fail(w, "totp enrollment", err)
		return
	}
	h.logger.Info("TOTP enabled", "username", p.Username)
	out := map[string]any{"recovery_codes": result.RecoveryCodes, "stage": string(auth.StageFull)}
	if result.Session != nil {
		for k, v := range newSessionReply(w, p, *result.Session) {
			out[k] = v
		}
	}
	reply(w, http.StatusCreated, out)
}

func (h *handler) disableTOTP(w http.ResponseWriter, r *http.Request) {
	var in struct {
		Password string `json:"password"`
		Code     string `json:"code"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "totp disable", err)
		return
	}
	p := principal(r)
	if err := h.svc.DisableTOTP(r.Context(), p, in.Password, in.Code); err != nil {
		h.fail(w, "totp disable", err)
		return
	}
	h.logger.Info("TOTP disabled", "username", p.Username)
	if p.Transport == auth.TransportCookie {
		clearSessionCookie(w)
	}
	w.WriteHeader(http.StatusNoContent)
}

func (h *handler) replaceRecoveryCodes(w http.ResponseWriter, r *http.Request) {
	codes, err := h.svc.RegenerateRecoveryCodes(r.Context(), principal(r))
	if err != nil {
		h.fail(w, "recovery codes", err)
		return
	}
	reply(w, http.StatusCreated, map[string]any{"recovery_codes": codes})
}
