// Package api serves the administrative HTTP API (/api/v1) of the panel:
// setup of the first administrator, sessions, API tokens and a first read
// endpoint guarded by a scope (ADR-0017).
//
// Credentials travel only in the request body (setup, login) or the
// Authorization header; neither is ever logged, and error replies never echo
// input secrets.
package api

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"math"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/accessstate"
	"github.com/1mishots/mimas/panel/internal/audit"
	"github.com/1mishots/mimas/panel/internal/auth"
	"github.com/1mishots/mimas/panel/internal/commands"
	"github.com/1mishots/mimas/panel/internal/entitlements"
	"github.com/1mishots/mimas/panel/internal/nodes"
	"github.com/1mishots/mimas/panel/internal/page"
	"github.com/1mishots/mimas/panel/internal/usage"
)

const maxBodyBytes = 16 << 10

type handler struct {
	svc    *auth.Service
	pool   *pgxpool.Pool
	rights *entitlements.Store
	nodes  *nodes.Store // nil when the control endpoint is not configured
	cmds   *commands.Store
	access *accessstate.Store
	ledger *usage.Store
	logger *slog.Logger
}

// New returns the /api/v1 handler.
func New(svc *auth.Service, pool *pgxpool.Pool, nodeStore *nodes.Store, logger *slog.Logger) http.Handler {
	h := &handler{svc: svc, pool: pool, rights: entitlements.New(pool), nodes: nodeStore, cmds: commands.New(pool), access: accessstate.New(pool), ledger: usage.New(pool), logger: logger}
	mux := http.NewServeMux()
	mux.HandleFunc("POST /api/v1/setup", h.setup)
	mux.HandleFunc("POST /api/v1/sessions", h.login)
	mux.HandleFunc("DELETE /api/v1/sessions/current", h.authenticated(h.logout))
	mux.HandleFunc("GET /api/v1/whoami", h.authenticated(h.whoami))
	mux.HandleFunc("POST /api/v1/api-tokens", h.authenticated(h.createToken))
	mux.HandleFunc("GET /api/v1/api-tokens", h.authenticated(h.listTokens))
	mux.HandleFunc("DELETE /api/v1/api-tokens/{id}", h.authenticated(h.revokeToken))
	mux.HandleFunc("GET /api/v1/users", h.authenticated(h.requireScope(auth.ScopeUsersRead, h.listUsers)))
	mux.HandleFunc("GET /api/v1/audit", h.authenticated(h.listAudit))
	mux.HandleFunc("PUT /api/v1/entitlements/{external_id}", h.authenticated(h.requireScope(auth.ScopeEntitlementsWrite, h.integration(h.putEntitlement))))
	mux.HandleFunc("GET /api/v1/entitlements/{external_id}", h.authenticated(h.requireScope(auth.ScopeEntitlementsRead, h.integration(h.getEntitlement))))
	mux.HandleFunc("GET /api/v1/entitlements", h.authenticated(h.requireScope(auth.ScopeEntitlementsRead, h.integration(h.listEntitlements))))
	mux.HandleFunc("GET /api/v1/entitlements/{external_id}/usage", h.authenticated(h.requireScope(auth.ScopeEntitlementsRead, h.integration(h.entitlementUsage))))
	mux.HandleFunc("POST /api/v1/nodes", h.authenticated(h.administrator(h.createNode)))
	mux.HandleFunc("GET /api/v1/nodes", h.authenticated(h.administrator(h.listNodes)))
	mux.HandleFunc("POST /api/v1/nodes/{id}/enrollment-tokens", h.authenticated(h.administrator(h.enrollmentToken)))
	mux.HandleFunc("DELETE /api/v1/nodes/{id}/certificate", h.authenticated(h.administrator(h.revokeNodeCertificate)))
	mux.HandleFunc("POST /api/v1/nodes/{id}/commands", h.authenticated(h.administrator(h.enqueueCommand)))
	mux.HandleFunc("GET /api/v1/nodes/{id}/commands", h.authenticated(h.administrator(h.listCommands)))
	mux.HandleFunc("POST /api/v1/nodes/{id}/commands/{command_id}/resolve", h.authenticated(h.administrator(h.resolveCommand)))
	mux.HandleFunc("GET /api/v1/nodes/{id}/access", h.authenticated(h.administrator(h.nodeAccess)))
	return mux
}

type principalKey struct{}

func principal(r *http.Request) auth.Principal {
	return r.Context().Value(principalKey{}).(auth.Principal)
}

// bearer returns the token of exactly one "Authorization: Bearer" header.
func bearer(r *http.Request) string {
	values := r.Header.Values("Authorization")
	if len(values) != 1 {
		return ""
	}
	scheme, token, found := strings.Cut(values[0], " ")
	if !found || !strings.EqualFold(scheme, "Bearer") {
		return ""
	}
	return token
}

func (h *handler) authenticated(next func(http.ResponseWriter, *http.Request)) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		p, err := h.svc.Authenticate(r.Context(), bearer(r))
		if err != nil {
			h.fail(w, "authenticate", err)
			return
		}
		ctx := context.WithValue(r.Context(), principalKey{}, p)
		// The actor of every change made for this request (MIM-SEC-004).
		actor := audit.Actor{Kind: audit.ActorAdmin, ID: p.Username}
		if p.Kind == auth.KindAPI {
			actor = audit.Actor{Kind: audit.ActorAPIToken, ID: p.CredentialID}
		}
		next(w, r.WithContext(audit.WithActor(ctx, actor)))
	}
}

func (h *handler) requireScope(scope string, next func(http.ResponseWriter, *http.Request)) func(http.ResponseWriter, *http.Request) {
	return func(w http.ResponseWriter, r *http.Request) {
		if !principal(r).Allows(scope) {
			h.fail(w, "scope", auth.ErrForbidden)
			return
		}
		next(w, r)
	}
}

// decode reads one bounded JSON object without unknown fields.
func decode(w http.ResponseWriter, r *http.Request, into any) error {
	r.Body = http.MaxBytesReader(w, r.Body, maxBodyBytes)
	data, err := io.ReadAll(r.Body)
	if err != nil {
		return err
	}
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(into); err != nil {
		return errBadJSON
	}
	if decoder.More() {
		return errBadJSON
	}
	var rest any
	if decoder.Decode(&rest) != io.EOF {
		return errBadJSON
	}
	return nil
}

var errBadJSON = errors.New("request body must be one JSON object with known fields")

func (h *handler) setup(w http.ResponseWriter, r *http.Request) {
	var in struct {
		SetupToken string `json:"setup_token"`
		Username   string `json:"username"`
		Password   string `json:"password"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "setup", err)
		return
	}
	admin, err := h.svc.CompleteSetup(r.Context(), in.SetupToken, in.Username, in.Password)
	if err != nil {
		h.fail(w, "setup", err)
		return
	}
	h.logger.Info("first administrator created", "admin_id", admin.ID, "username", admin.Username)
	reply(w, http.StatusCreated, map[string]string{"id": admin.ID, "username": admin.Username})
}

func (h *handler) login(w http.ResponseWriter, r *http.Request) {
	var in struct {
		Username string `json:"username"`
		Password string `json:"password"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "login", err)
		return
	}
	session, err := h.svc.Login(r.Context(), in.Username, in.Password)
	if err != nil {
		h.fail(w, "login", err)
		return
	}
	reply(w, http.StatusCreated, map[string]any{"token": session.Token, "expires_at": session.ExpiresAt.UTC()})
}

func (h *handler) logout(w http.ResponseWriter, r *http.Request) {
	if err := h.svc.Logout(r.Context(), principal(r)); err != nil {
		h.fail(w, "logout", err)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(http.StatusNoContent)
}

func (h *handler) whoami(w http.ResponseWriter, r *http.Request) {
	p := principal(r)
	out := map[string]any{"kind": "session", "admin_id": p.AdminID, "username": p.Username, "scopes": auth.Scopes()}
	if p.Kind == auth.KindAPI {
		out["kind"], out["token_id"], out["token_name"], out["scopes"] = "api_token", p.CredentialID, p.Name, p.Scopes
		out["integration"] = p.Integration
	}
	reply(w, http.StatusOK, out)
}

func (h *handler) createToken(w http.ResponseWriter, r *http.Request) {
	var in struct {
		Name        string   `json:"name"`
		Scopes      []string `json:"scopes"`
		ExpiresIn   string   `json:"expires_in"`
		Integration string   `json:"integration"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "create token", err)
		return
	}
	ttl, err := time.ParseDuration(in.ExpiresIn)
	if err != nil {
		h.fail(w, "create token", fmt.Errorf("%w: expires_in must be a duration such as 720h", auth.ErrInvalidRequest))
		return
	}
	created, err := h.svc.CreateAPIToken(r.Context(), principal(r), auth.APITokenRequest{Name: in.Name, Scopes: in.Scopes, TTL: ttl, Integration: in.Integration})
	if err != nil {
		h.fail(w, "create token", err)
		return
	}
	h.logger.Info("API token created", "token_id", created.ID, "scopes", strings.Join(created.Scopes, ","), "by", principal(r).Username)
	reply(w, http.StatusCreated, map[string]any{"id": created.ID, "token": created.Token, "name": created.Name,
		"scopes": created.Scopes, "integration": created.Integration, "expires_at": created.ExpiresAt.UTC()})
}

func (h *handler) listTokens(w http.ResponseWriter, r *http.Request) {
	pg, err := page.Parse(r.URL.Query())
	if err != nil {
		h.fail(w, "list tokens", err)
		return
	}
	tokens, err := h.svc.ListAPITokens(r.Context(), principal(r), pg.After, pg.Limit)
	if err != nil {
		h.fail(w, "list tokens", err)
		return
	}
	out := make([]map[string]any, 0, len(tokens))
	for _, t := range tokens {
		out = append(out, map[string]any{"id": t.ID, "name": t.Name, "scopes": t.Scopes, "created_at": t.CreatedAt.UTC(),
			"expires_at": t.ExpiresAt.UTC(), "revoked_at": t.RevokedAt, "last_used_at": t.LastUsedAt})
	}
	last := ""
	if len(tokens) > 0 {
		last = tokens[len(tokens)-1].ID
	}
	reply(w, http.StatusOK, map[string]any{"api_tokens": out, "next_after": page.Next(len(tokens), pg.Limit, last)})
}

func (h *handler) revokeToken(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	if err := h.svc.RevokeAPIToken(r.Context(), principal(r), id); err != nil {
		h.fail(w, "revoke token", err)
		return
	}
	h.logger.Info("API token revoked", "token_id", id, "by", principal(r).Username)
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(http.StatusNoContent)
}

// listUsers returns a page of users in handle order (handles are unique).
func (h *handler) listUsers(w http.ResponseWriter, r *http.Request) {
	pg, err := page.Parse(r.URL.Query())
	if err == nil && pg.After != "" && !handlePattern.MatchString(pg.After) {
		err = fmt.Errorf("%w: after must be a user handle", page.ErrInvalid)
	}
	if err != nil {
		h.fail(w, "list users", err)
		return
	}
	rows, err := h.pool.Query(r.Context(), `SELECT id, handle, display_name FROM mimas.users WHERE $1 = '' OR handle > $1
		ORDER BY handle LIMIT $2`, pg.After, pg.Limit)
	if err != nil {
		h.fail(w, "list users", err)
		return
	}
	users, err := pgx.CollectRows(rows, func(row pgx.CollectableRow) (map[string]any, error) {
		var id, handle string
		var display *string
		err := row.Scan(&id, &handle, &display)
		return map[string]any{"id": id, "handle": handle, "display_name": display}, err
	})
	if err != nil {
		h.fail(w, "list users", err)
		return
	}
	last := ""
	if len(users) > 0 {
		last = users[len(users)-1]["handle"].(string)
	}
	reply(w, http.StatusOK, map[string]any{"users": users, "next_after": page.Next(len(users), pg.Limit, last)})
}

// fail maps an error to a status. Messages are fixed texts from the auth
// package; internal errors are logged by SQLSTATE only, without details.
func (h *handler) fail(w http.ResponseWriter, operation string, err error) {
	var locked *auth.LockedError
	var tooLarge *http.MaxBytesError
	status, code := http.StatusInternalServerError, "internal_error"
	message := "internal error"
	switch {
	case errors.As(err, &tooLarge):
		status, code, message = http.StatusRequestEntityTooLarge, "too_large", "request body is too large"
	case errors.Is(err, errBadJSON), errors.Is(err, page.ErrInvalid), errors.Is(err, auth.ErrInvalidPage), errors.Is(err, audit.ErrInvalid),
		errors.Is(err, accessstate.ErrInvalid):
		status, code, message = http.StatusBadRequest, "bad_request", err.Error()
	case errors.Is(err, auth.ErrInvalidRequest), errors.Is(err, auth.ErrWeakPassword), errors.Is(err, auth.ErrInvalidUsername):
		status, code, message = http.StatusBadRequest, "bad_request", err.Error()
	case errors.Is(err, auth.ErrUnauthenticated):
		w.Header().Set("WWW-Authenticate", "Bearer")
		status, code, message = http.StatusUnauthorized, "unauthenticated", err.Error()
	case errors.Is(err, auth.ErrInvalidCredentials), errors.Is(err, auth.ErrInvalidSetupToken):
		status, code, message = http.StatusUnauthorized, "invalid_credentials", err.Error()
	case errors.As(err, &locked):
		w.Header().Set("Retry-After", strconv.Itoa(int(math.Ceil(locked.RetryAfter.Seconds()))))
		status, code, message = http.StatusTooManyRequests, "locked", "too many failed logins; try again later"
	case errors.Is(err, auth.ErrBusy):
		w.Header().Set("Retry-After", "1")
		status, code, message = http.StatusServiceUnavailable, "busy", err.Error()
	case errors.Is(err, auth.ErrForbidden):
		status, code, message = http.StatusForbidden, "forbidden", err.Error()
	case errors.Is(err, auth.ErrNotFound):
		status, code, message = http.StatusNotFound, "not_found", err.Error()
	case errors.Is(err, entitlements.ErrInvalid):
		status, code, message = http.StatusBadRequest, "bad_request", err.Error()
	case errors.Is(err, entitlements.ErrEventReused):
		status, code, message = http.StatusConflict, "event_id_reused", err.Error()
	case errors.Is(err, entitlements.ErrNotFound):
		status, code, message = http.StatusNotFound, "not_found", err.Error()
	case errors.Is(err, nodes.ErrInvalid):
		status, code, message = http.StatusBadRequest, "bad_request", err.Error()
	case errors.Is(err, nodes.ErrExists):
		status, code, message = http.StatusConflict, "exists", err.Error()
	case errors.Is(err, nodes.ErrNotFound), errors.Is(err, accessstate.ErrNotFound):
		status, code, message = http.StatusNotFound, "not_found", err.Error()
	case errors.Is(err, commands.ErrInvalid):
		status, code, message = http.StatusBadRequest, "bad_request", err.Error()
	case errors.Is(err, commands.ErrUnsupported):
		status, code, message = http.StatusConflict, "unsupported_by_node", err.Error()
	case errors.Is(err, commands.ErrBacklog):
		// The node's queue is full: retry after it delivers and finishes.
		w.Header().Set("Retry-After", "30")
		status, code, message = http.StatusTooManyRequests, "queue_full", err.Error()
	case errors.Is(err, commands.ErrNotFound), errors.Is(err, commands.ErrForbidden):
		// Another node's command is not found under this node.
		status, code, message = http.StatusNotFound, "not_found", commands.ErrNotFound.Error()
	case errors.Is(err, commands.ErrConflict):
		status, code, message = http.StatusConflict, "conflict", err.Error()
	case errors.Is(err, commands.ErrNotAdmin):
		status, code, message = http.StatusForbidden, "forbidden", err.Error()
	case errors.Is(err, errControlOff):
		status, code, message = http.StatusServiceUnavailable, "control_not_configured", err.Error()
	case errors.Is(err, auth.ErrAlreadySetUp):
		status, code, message = http.StatusConflict, "already_set_up", err.Error()
	default:
		var pg *pgconn.PgError
		sqlstate := ""
		if errors.As(err, &pg) {
			sqlstate = pg.Code
		}
		h.logger.Error("request failed", "operation", operation, "sqlstate", sqlstate)
	}
	reply(w, status, map[string]string{"error": code, "message": message})
}

func reply(w http.ResponseWriter, status int, body any) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	// No HTML escaping: a command payload is sent as the exact bytes its
	// checksum covers (Codex review of PR #25).
	encoder := json.NewEncoder(w)
	encoder.SetEscapeHTML(false)
	_ = encoder.Encode(body)
}

type statusRecorder struct {
	http.ResponseWriter
	status int
}

func (s *statusRecorder) WriteHeader(code int) {
	s.status = code
	s.ResponseWriter.WriteHeader(code)
}

// Unwrap lets http.ResponseController reach Flush and deadlines of the real
// writer: without it the HTTP/2 stream behind AccessLog closed at once
// (found by the step 5c real-binary test).
func (s *statusRecorder) Unwrap() http.ResponseWriter { return s.ResponseWriter }

// AccessLog records method, path, status and duration only: never headers,
// the query string or the body, which may carry credentials.
func AccessLog(logger *slog.Logger, next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		start := time.Now()
		rec := &statusRecorder{ResponseWriter: w, status: http.StatusOK}
		next.ServeHTTP(rec, r)
		logger.Info("http request", "method", r.Method, "path", r.URL.Path, "status", rec.status,
			"duration_ms", time.Since(start).Milliseconds())
	})
}

// handlePattern is the users.handle rule of the schema (00001).
var handlePattern = regexp.MustCompile(`^[a-z0-9][a-z0-9._-]{0,63}$`)

// listAudit returns a page of the audit log (MIM-SEC-004): only an
// administrator session reads it; filters by action and target.
func (h *handler) listAudit(w http.ResponseWriter, r *http.Request) {
	if principal(r).Kind != auth.KindSession {
		h.fail(w, "audit", auth.ErrForbidden)
		return
	}
	pg, err := page.Parse(r.URL.Query())
	var after int64
	if err == nil && pg.After != "" {
		after, err = strconv.ParseInt(pg.After, 10, 64)
		if err != nil {
			err = fmt.Errorf("%w: after must be an audit record id", page.ErrInvalid)
		}
	}
	if err != nil {
		h.fail(w, "audit", err)
		return
	}
	f := audit.Filter{Action: r.URL.Query().Get("action"), TargetID: r.URL.Query().Get("target_id")}
	list, err := audit.New(h.pool).List(r.Context(), f, after, pg.Limit)
	if err != nil {
		h.fail(w, "audit", err)
		return
	}
	last := ""
	if len(list) > 0 {
		last = strconv.FormatInt(list[len(list)-1].ID, 10)
	}
	reply(w, http.StatusOK, map[string]any{"events": list, "next_after": page.Next(len(list), pg.Limit, last)})
}
