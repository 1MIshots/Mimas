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
	"crypto/ed25519"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/netip"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/accessstate"
	"github.com/1mishots/mimas/panel/internal/audit"
	"github.com/1mishots/mimas/panel/internal/auth"
	"github.com/1mishots/mimas/panel/internal/commands"
	"github.com/1mishots/mimas/panel/internal/entitlements"
	"github.com/1mishots/mimas/panel/internal/nodes"
	"github.com/1mishots/mimas/panel/internal/page"
	"github.com/1mishots/mimas/panel/internal/server"
	"github.com/1mishots/mimas/panel/internal/usage"
	"github.com/1mishots/mimas/panel/internal/webui"
)

const maxBodyBytes = 16 << 10

// maxConfirmBytes bounds a confirmation of rights: 500 rights with the
// longest external_id fit (ADR-0024 п. 7а).
const maxConfirmBytes = 128 << 10

type handler struct {
	svc     *auth.Service
	pool    *pgxpool.Pool
	rights  *entitlements.Store
	nodes   *nodes.Store // nil when the control endpoint is not configured
	cmds    *commands.Store
	access  *accessstate.Store
	ledger  *usage.Store
	logger  *slog.Logger
	web     web
	class   Class
	proxies []netip.Prefix // trusted proxies in front of this listener
	allowed []netip.Prefix // the integration list; nil: not restricted
	// attempts counts the attempt routes per client address; nil: no limit.
	attempts *server.RateLimit
	refused  func(limit string) // the thinned log of refused requests
	// The bot's requests on a non-admin listener, per client address and
	// per API token; nil: no limit.
	addressRequests, tokenRequests *server.RateLimit
	confirm                        confirmer
	paths                          *http.ServeMux      // route paths without methods: tells 405 from 404
	methods                        map[string][]string // the methods of each route path
	// ui serves the web interface on the admin listener only (ADR-0022
	// п. 2); nil elsewhere.
	ui http.Handler
	// recoveryKey checks an uploaded EpochAdvance; nil: not configured.
	recoveryKey ed25519.PublicKey
}

// New returns the /api/v1 handler. Every route is registered from the route
// table (routes.go); a dangerous operation needs the session's TOTP
// confirmation, which the auth service keeps.
func New(svc *auth.Service, pool *pgxpool.Pool, nodeStore *nodes.Store, logger *slog.Logger, opts Options) (http.Handler, error) {
	return newAPI(svc, pool, nodeStore, logger, opts, svc)
}

func newAPI(svc *auth.Service, pool *pgxpool.Pool, nodeStore *nodes.Store, logger *slog.Logger, opts Options, confirm confirmer) (http.Handler, error) {
	w, err := newWeb(opts.WebOrigins)
	if err != nil {
		return nil, err
	}
	switch opts.Class {
	case ClassAll:
	case ClassAdmin:
		if !w.enabled() {
			return nil, errors.New("the admin listener needs the admin origin")
		}
		if opts.TrustedProxies != nil || opts.AllowedIPs != nil {
			return nil, errors.New("no proxy and no integration list on an admin listener")
		}
	case ClassIntegration:
		if w.enabled() {
			return nil, errors.New("the integration listener has no browser sessions")
		}
	default:
		return nil, fmt.Errorf("unknown route class %d", opts.Class)
	}
	if opts.AllowedIPs != nil && opts.Class != ClassIntegration {
		return nil, errors.New("the integration list is only for the integration listener")
	}
	if opts.LoginPerMinute < 0 || opts.IntegrationTokenPerMinute < 0 || opts.IntegrationAddressPerMinute < 0 {
		return nil, errors.New("a rate must not be negative")
	}
	h := &handler{svc: svc, pool: pool, rights: entitlements.New(pool), nodes: nodeStore, cmds: commands.New(pool),
		access: accessstate.New(pool), ledger: usage.New(pool), logger: logger, web: w, class: opts.Class,
		proxies: opts.TrustedProxies, allowed: opts.AllowedIPs, confirm: confirm, recoveryKey: opts.RecoveryKey}
	if opts.Class == ClassAdmin {
		h.ui = webui.Handler()
	}
	if opts.LoginPerMinute > 0 {
		if h.attempts, err = server.NewRateLimit(opts.LoginPerMinute); err != nil {
			return nil, err
		}
	}
	if opts.IntegrationAddressPerMinute > 0 {
		if h.addressRequests, err = server.NewRateLimit(opts.IntegrationAddressPerMinute); err != nil {
			return nil, err
		}
	}
	if opts.IntegrationTokenPerMinute > 0 {
		if h.tokenRequests, err = server.NewRateLimit(opts.IntegrationTokenPerMinute); err != nil {
			return nil, err
		}
	}
	listener := opts.Listener
	if listener == "" {
		listener = "api"
	}
	h.refused = server.RefusalLog(logger, listener, time.Minute)
	mux := http.NewServeMux()
	h.paths = http.NewServeMux()
	h.methods = map[string][]string{}
	for _, rt := range h.table(opts.Class) {
		mux.Handle(rt.pattern, h.guard(rt))
		method, path, _ := strings.Cut(rt.pattern, " ")
		if _, seen := h.methods[path]; !seen {
			h.paths.Handle(path, http.NotFoundHandler())
		}
		h.methods[path] = append(h.methods[path], method)
	}
	mux.HandleFunc("/", h.notFound)
	if opts.Class == ClassAdmin {
		return h.secure(h.adminHost(mux)), nil
	}
	return h.secure(h.clientAddress(mux)), nil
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

// decode reads one bounded JSON object without unknown fields.
func decode(w http.ResponseWriter, r *http.Request, into any) error {
	return decodeUpTo(w, r, into, maxBodyBytes)
}

// decodeUpTo is decode with its own bound.
func decodeUpTo(w http.ResponseWriter, r *http.Request, into any, limit int64) error {
	r.Body = http.MaxBytesReader(w, r.Body, limit)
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

// recover spends a recovery token made on the host and sets the account's
// new password (ADR-0026 п. 9): TOTP is reset and every session ends, so
// the reply carries no session; the next login enrolls TOTP again.
func (h *handler) recover(w http.ResponseWriter, r *http.Request) {
	var in struct {
		RecoveryToken string `json:"recovery_token"`
		Password      string `json:"password"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "recovery", err)
		return
	}
	username, err := h.svc.Recover(r.Context(), in.RecoveryToken, in.Password)
	if err != nil {
		h.fail(w, "recovery", err)
		return
	}
	h.logger.Warn("administrator access recovered from the host", "username", username)
	reply(w, http.StatusOK, map[string]string{"username": username})
}

// login issues a Bearer session (scripts) or, with "web": true, a browser
// session in the __Host- cookie. A browser login must come from the admin
// page itself (login CSRF); its reply carries the session's CSRF token, a
// separate random value, and never the session token (ADR-0023).
func (h *handler) login(w http.ResponseWriter, r *http.Request) {
	var in struct {
		Username string `json:"username"`
		Password string `json:"password"`
		Web      bool   `json:"web"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "login", err)
		return
	}
	if !in.Web {
		session, err := h.svc.Login(r.Context(), in.Username, in.Password)
		if err != nil {
			h.fail(w, "login", err)
			return
		}
		reply(w, http.StatusCreated, sessionReply(session, auth.TransportBearer))
		return
	}
	switch {
	case !h.web.enabled():
		h.fail(w, "login", errNoWebSessions)
		return
	case !h.web.hostAllowed(r):
		h.fail(w, "login", errWrongHost)
		return
	case !h.web.sameOrigin(r):
		h.fail(w, "login", auth.ErrCSRF)
		return
	}
	session, err := h.svc.LoginWeb(r.Context(), in.Username, in.Password)
	if err != nil {
		h.fail(w, "login", err)
		return
	}
	setSessionCookie(w, session.Token)
	reply(w, http.StatusCreated, sessionReply(session, auth.TransportCookie))
}

// sessionReply describes a new session: a Bearer session's token, or a
// cookie session's CSRF token (its token is only in the cookie), with the
// stage that says what the session may do next (ADR-0023 п.10–11).
func sessionReply(session auth.Session, transport auth.Transport) map[string]any {
	out := map[string]any{"role": string(session.Role), "stage": string(session.Stage), "expires_at": session.ExpiresAt.UTC()}
	if transport == auth.TransportCookie {
		out["csrf_token"] = session.CSRF
	} else {
		out["token"] = session.Token
	}
	return out
}

func (h *handler) logout(w http.ResponseWriter, r *http.Request) {
	if err := h.svc.Logout(r.Context(), principal(r)); err != nil {
		h.fail(w, "logout", err)
		return
	}
	if _, hasCookie, _ := sessionCookie(r); hasCookie {
		clearSessionCookie(w)
	}
	w.WriteHeader(http.StatusNoContent)
}

func (h *handler) whoami(w http.ResponseWriter, r *http.Request) {
	p := principal(r)
	out := map[string]any{"kind": "session", "admin_id": p.AdminID, "username": p.Username, "role": string(p.Role), "stage": string(p.Stage),
		"scopes": auth.Scopes()}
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
			"expires_at": t.ExpiresAt.UTC(), "revoked_at": t.RevokedAt, "last_used_at": t.LastUsedAt, "integration": t.Integration})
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

func reply(w http.ResponseWriter, status int, body any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	// No HTML escaping: a command payload is sent as the exact bytes its
	// checksum covers (Codex review of PR #25).
	encoder := json.NewEncoder(w)
	encoder.SetEscapeHTML(false)
	_ = encoder.Encode(body)
}

type statusRecorder struct {
	http.ResponseWriter
	status      int
	rateLimited bool
}

func (s *statusRecorder) WriteHeader(code int) {
	s.status = code
	s.ResponseWriter.WriteHeader(code)
}

// Unwrap lets http.ResponseController reach Flush and deadlines of the real
// writer: without it the HTTP/2 stream behind AccessLog closed at once
// (found by the step 5c real-binary test).
func (s *statusRecorder) Unwrap() http.ResponseWriter { return s.ResponseWriter }

func omitRateLimitAccessLog(w http.ResponseWriter) {
	for {
		if rec, ok := w.(*statusRecorder); ok {
			rec.rateLimited = true
			return
		}
		wrapper, ok := w.(interface{ Unwrap() http.ResponseWriter })
		if !ok {
			return
		}
		w = wrapper.Unwrap()
	}
}

// AccessLog records method, path, status, duration and the correlation_id
// of the reply only: never headers, the query string or the body, which may
// carry credentials. The rate limiter emits its own aggregated log.
func AccessLog(logger *slog.Logger, next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		start := time.Now()
		r, id := withCorrelation(r)
		rec := &statusRecorder{ResponseWriter: w, status: http.StatusOK}
		next.ServeHTTP(rec, r)
		if rec.rateLimited {
			return
		}
		logger.Info("http request", "method", r.Method, "path", r.URL.Path, "status", rec.status,
			"duration_ms", time.Since(start).Milliseconds(), "correlation_id", id)
	})
}

// handlePattern is the users.handle rule of the schema (00001).
var handlePattern = regexp.MustCompile(`^[a-z0-9][a-z0-9._-]{0,63}$`)

// listAudit returns a page of the audit log (MIM-SEC-004) to every role's
// session (the route table); filters by action and target.
func (h *handler) listAudit(w http.ResponseWriter, r *http.Request) {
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
