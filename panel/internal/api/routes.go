package api

import (
	"context"
	"fmt"
	"net/http"
	"slices"
	"strings"

	"github.com/1mishots/mimas/panel/internal/audit"
	"github.com/1mishots/mimas/panel/internal/auth"
	"github.com/1mishots/mimas/panel/internal/server"
)

// access says who may call a route (ADR-0023 п.2). The route table below is
// the only place the server decides it; tests compare the table with their
// own expectation and call every route with every role.
type access struct {
	public  bool        // no credential (setup, recovery, login)
	attempt bool        // checks a secret a guesser could try: limited per client address first (ADR-0026 п. 12)
	roles   []auth.Role // administrator sessions with one of these roles
	tokens  string      // API tokens: "" none, anyToken every token, otherwise the scope required
	confirm bool        // dangerous: needs a fresh TOTP confirmation of the session (п.16)
	// stages a session may be in; nil is a full session only (ADR-0023
	// п.10–11). A restricted session reaches only a route that lists its stage.
	stages []auth.Stage
	// adminListener: only a separate admin listener serves it, never the
	// single A1 listener that faces the internet (ADR-0026 п. 9, Codex
	// review #87).
	adminListener bool
}

const anyToken = "*"

type route struct {
	pattern string
	class   Class
	access
	handle http.HandlerFunc
}

// Class says on which listener a route exists (ADR-0026 п. 2): an admin
// route on the administrator's own listener, an integration route on
// `listen` for the bot's panel. Every route has exactly one class; a pattern
// both have is two routes, each with its own access.
type Class int

const (
	// ClassAll serves every route on one listener, as in A1: the panel runs
	// without an `admin` block. It is not the class of any route.
	ClassAll Class = iota
	// ClassAdmin: the UI and the administrative API, administrator sessions
	// only.
	ClassAdmin
	// ClassIntegration: the Entitlement API and the token reads, API tokens
	// only (ADR-0026 п. 3).
	ClassIntegration
)

var (
	everyRole      = []auth.Role{auth.RoleAdministrator, auth.RoleOperator, auth.RoleReadOnly}
	nodeWriters    = []auth.Role{auth.RoleAdministrator, auth.RoleOperator}
	administrators = []auth.Role{auth.RoleAdministrator}
	// everyStage: logging out and asking who one is work in every stage;
	// enrolling: enabling TOTP works without it (an account without TOTP), after
	// a recovery code and in a full session (a new seed).
	everyStage   = auth.Stages()
	secondFactor = []auth.Stage{auth.StageSecondFactor}
	enrolling    = []auth.Stage{auth.StageEnrollment, auth.StageRecovery, auth.StageFull}
)

// routes is the matrix of ADR-0023 (В2-а): Operator manages nodes and
// commands; accounts, API tokens and closing needs_check by hand are for an
// Administrator, and are dangerous operations. Every role has its own
// password and TOTP (п.3, the last row of the matrix).
func (h *handler) routes() []route {
	return []route{
		{"POST /api/v1/setup", ClassAdmin, access{public: true, attempt: true}, h.setup},
		{"POST /api/v1/recovery", ClassAdmin, access{public: true, attempt: true, adminListener: true}, h.recover},
		{"POST /api/v1/sessions", ClassAdmin, access{public: true, attempt: true}, h.login},
		{"DELETE /api/v1/sessions/current", ClassAdmin, access{roles: everyRole, stages: everyStage}, h.logout},
		{"POST /api/v1/sessions/current/second-factor", ClassAdmin, access{roles: everyRole, stages: secondFactor, attempt: true}, h.secondFactor},
		{"POST /api/v1/sessions/current/confirmation", ClassAdmin, access{roles: everyRole, attempt: true}, h.confirmSession},
		{"GET /api/v1/whoami", ClassAdmin, access{roles: everyRole, stages: everyStage}, h.whoami},
		{"GET /api/v1/whoami", ClassIntegration, access{tokens: anyToken}, h.whoami},
		{"PUT /api/v1/me/password", ClassAdmin, access{roles: everyRole}, h.changePassword},
		{"GET /api/v1/me/totp", ClassAdmin, access{roles: everyRole}, h.totpStatus},
		{"POST /api/v1/me/totp/enrollment", ClassAdmin, access{roles: everyRole, stages: enrolling, confirm: true}, h.startEnrollment},
		{"POST /api/v1/me/totp/enrollment/confirm", ClassAdmin, access{roles: everyRole, stages: enrolling}, h.confirmEnrollment},
		{"POST /api/v1/me/totp/disable", ClassAdmin, access{roles: everyRole}, h.disableTOTP},
		{"POST /api/v1/me/recovery-codes", ClassAdmin, access{roles: everyRole, confirm: true}, h.replaceRecoveryCodes},
		{"GET /api/v1/admins", ClassAdmin, access{roles: administrators}, h.listAdmins},
		{"POST /api/v1/admins", ClassAdmin, access{roles: administrators, confirm: true}, h.createAdmin},
		{"PATCH /api/v1/admins/{id}", ClassAdmin, access{roles: administrators, confirm: true}, h.updateAdmin},
		{"POST /api/v1/api-tokens", ClassAdmin, access{roles: administrators, confirm: true}, h.createToken},
		{"GET /api/v1/api-tokens", ClassAdmin, access{roles: administrators}, h.listTokens},
		{"DELETE /api/v1/api-tokens/{id}", ClassAdmin, access{roles: administrators, confirm: true}, h.revokeToken},
		{"GET /api/v1/users", ClassAdmin, access{roles: everyRole}, h.listUsers},
		{"GET /api/v1/users", ClassIntegration, access{tokens: auth.ScopeUsersRead}, h.listUsers},
		{"GET /api/v1/admin/integrations/{integration}/entitlements", ClassAdmin, access{roles: everyRole}, h.listAdminEntitlements},
		{"GET /api/v1/admin/integrations/{integration}/entitlements/{external_id}", ClassAdmin, access{roles: everyRole}, h.getAdminEntitlement},
		{"GET /api/v1/admin/integrations/{integration}/entitlements/{external_id}/usage", ClassAdmin, access{roles: everyRole}, h.adminEntitlementUsage},
		{"GET /api/v1/audit", ClassAdmin, access{roles: everyRole}, h.listAudit},
		{"GET /api/v1/alerts", ClassAdmin, access{roles: everyRole}, h.listAlerts},
		{"GET /api/v1/recovery-mode", ClassAdmin, access{roles: everyRole}, h.recoveryMode},
		{"POST /api/v1/recovery-mode/finish", ClassAdmin, access{roles: administrators, confirm: true}, h.control(h.finishRecovery)},
		{"GET /api/v1/recovery-mode/rights", ClassAdmin, access{roles: everyRole}, h.pendingRights},
		{"POST /api/v1/recovery-mode/rights/{id}/confirm", ClassAdmin, access{roles: administrators, confirm: true}, h.confirmRightByHand},
		{"POST /api/v1/alerts/{id}/acknowledge", ClassAdmin, access{roles: administrators}, h.acknowledgeAlert},
		{"POST /api/v1/recovery-mode/epoch-advance", ClassAdmin, access{roles: administrators, confirm: true}, h.control(h.advanceEpoch)},
		{"POST /api/v1/audit/export", ClassAdmin, access{roles: administrators, confirm: true}, h.exportAudit},
		{"PUT /api/v1/entitlements/{external_id}", ClassIntegration, access{tokens: auth.ScopeEntitlementsWrite}, h.putEntitlement},
		{"GET /api/v1/entitlements/{external_id}", ClassIntegration, access{tokens: auth.ScopeEntitlementsRead}, h.getEntitlement},
		{"GET /api/v1/entitlements", ClassIntegration, access{tokens: auth.ScopeEntitlementsRead}, h.listEntitlements},
		{"GET /api/v1/entitlements/{external_id}/usage", ClassIntegration, access{tokens: auth.ScopeEntitlementsRead}, h.entitlementUsage},
		{"GET /api/v1/reconciliation", ClassIntegration, access{tokens: auth.ScopeEntitlementsRead}, h.reconciliationStatus},
		{"POST /api/v1/reconciliation/confirm", ClassIntegration, access{tokens: auth.ScopeEntitlementsWrite}, h.confirmRights},
		{"POST /api/v1/reconciliation/complete", ClassIntegration, access{tokens: auth.ScopeEntitlementsWrite}, h.completeReconciliation},
		{"POST /api/v1/nodes", ClassAdmin, access{roles: nodeWriters}, h.control(h.createNode)},
		{"GET /api/v1/nodes", ClassAdmin, access{roles: everyRole}, h.control(h.listNodes)},
		{"POST /api/v1/nodes/{id}/enrollment-tokens", ClassAdmin, access{roles: nodeWriters}, h.control(h.enrollmentToken)},
		{"DELETE /api/v1/nodes/{id}/certificate", ClassAdmin, access{roles: nodeWriters}, h.control(h.revokeNodeCertificate)},
		{"POST /api/v1/nodes/{id}/commands", ClassAdmin, access{roles: nodeWriters}, h.control(h.enqueueCommand)},
		{"GET /api/v1/nodes/{id}/commands", ClassAdmin, access{roles: everyRole}, h.control(h.listCommands)},
		{"POST /api/v1/nodes/{id}/commands/{command_id}/resolve", ClassAdmin, access{roles: administrators, confirm: true}, h.control(h.resolveCommand)},
		{"GET /api/v1/nodes/{id}/access", ClassAdmin, access{roles: everyRole}, h.control(h.nodeAccess)},
		{"POST /api/v1/nodes/{id}/declare-unreachable", ClassAdmin, access{roles: administrators, confirm: true}, h.declareUnreachable},
	}
}

// table returns the routes a listener of the class serves. The single A1
// listener serves a pattern both classes have as one route that admits
// either's callers, and not the routes only an admin listener serves.
func (h *handler) table(class Class) []route {
	var routes []route
	index := map[string]int{}
	for _, rt := range h.routes() {
		if class == ClassAll && rt.adminListener {
			continue
		}
		if class != ClassAll {
			if rt.class == class {
				routes = append(routes, rt)
			}
			continue
		}
		i, seen := index[rt.pattern]
		if !seen {
			index[rt.pattern] = len(routes)
			routes = append(routes, rt)
			continue
		}
		merged := &routes[i]
		merged.roles = append(slices.Clone(merged.roles), rt.roles...)
		if merged.stages == nil {
			merged.stages = rt.stages
		}
		if merged.tokens == "" {
			merged.tokens = rt.tokens
		}
		merged.public = merged.public || rt.public
		merged.attempt = merged.attempt || rt.attempt
		merged.confirm = merged.confirm || rt.confirm
	}
	return routes
}

func (a access) allows(p auth.Principal) bool {
	switch p.Kind {
	case auth.KindSession:
		return slices.Contains(a.roles, p.Role)
	case auth.KindAPI:
		return a.tokens == anyToken || a.tokens != "" && slices.Contains(p.Scopes, a.tokens)
	}
	return false
}

// stageAllowed: an API token has no stage; a session must be in a stage
// the route lists (a full one when it lists none).
func (a access) stageAllowed(p auth.Principal) bool {
	if p.Kind != auth.KindSession {
		return true
	}
	if a.stages == nil {
		return p.Stage == auth.StageFull
	}
	return slices.Contains(a.stages, p.Stage)
}

// needsConfirmation: a dangerous route asks every full session and every
// token for a confirmation. A restricted session reaches a dangerous route
// only where the table lists its stage (enrolling a seed) and cannot hold a
// confirmation; there the service limits it: an enrollment session only
// while the account has no TOTP, a recovery session only after a spent
// recovery code.
func (a access) needsConfirmation(p auth.Principal) bool {
	return a.confirm && (p.Kind != auth.KindSession || p.Stage == auth.StageFull)
}

// confirmer tells whether a session confirmed a dangerous operation with a
// TOTP code in the last five minutes (ADR-0023 п.16, В15-а). The program's
// is the auth service; tests may substitute one.
type confirmer interface {
	Confirmed(ctx context.Context, p auth.Principal) (bool, error)
}

// guard checks, in order: the attempts of the client address on a route
// that checks a secret (429), who calls (401), the session's stage (403
// second_factor_required or totp_enrollment_required), whether the route
// allows that role or token (403 forbidden), and a confirmation for a
// dangerous route (403 confirmation_required). Nothing runs before all pass.
func (h *handler) guard(rt route) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if rt.attempt && h.attempts != nil {
			if wait := h.attempts.Take(server.AddressKey(requestAddress(r))); wait > 0 {
				h.refused("login")
				h.fail(w, "rate", rateLimited{wait, "login attempts from this address"})
				return
			}
		}
		if rt.public {
			rt.handle(w, r)
			return
		}
		p, err := h.credentials(r)
		if err != nil {
			h.fail(w, "authenticate", err)
			return
		}
		// The bot's requests are counted per token once the token is known
		// (ADR-0026 п. 12); an unknown token spends nothing of a real one.
		if p.Kind == auth.KindAPI && h.tokenRequests != nil {
			if wait := h.tokenRequests.Take(p.CredentialID); wait > 0 {
				h.refused("token")
				h.fail(w, "rate", rateLimited{wait, "requests with this API token"})
				return
			}
		}
		// Only an accepted request records the token's use (issue #82).
		if p.Kind == auth.KindAPI {
			if err := h.svc.MarkTokenUsed(r.Context(), p); err != nil {
				h.fail(w, "authenticate", err)
				return
			}
		}
		if !rt.stageAllowed(p) {
			h.fail(w, "access", auth.StageError(p.Stage))
			return
		}
		if !rt.allows(p) {
			h.fail(w, "access", auth.ErrForbidden)
			return
		}
		if rt.needsConfirmation(p) {
			ok, err := h.confirm.Confirmed(r.Context(), p)
			if err != nil {
				h.fail(w, "confirm", err)
				return
			}
			if !ok {
				h.fail(w, "confirm", errNeedsConfirmation)
				return
			}
		}
		ctx := context.WithValue(r.Context(), principalKey{}, p)
		// The actor of every change made for this request (MIM-SEC-004).
		actor := audit.Actor{Kind: audit.ActorAdmin, ID: p.Username}
		if p.Kind == auth.KindAPI {
			actor = audit.Actor{Kind: audit.ActorAPIToken, ID: p.CredentialID}
		}
		rt.handle(w, r.WithContext(audit.WithActor(ctx, actor)))
	})
}

// notFound answers every other path or method with a catalogued error:
// 405 with Allow for a known path, 404 otherwise. On the admin listener a
// GET or HEAD outside /api/ is the web interface instead (ADR-0022 п. 2): it
// needs no credential and routes itself; the API keeps its JSON errors.
func (h *handler) notFound(w http.ResponseWriter, r *http.Request) {
	if h.ui != nil && (r.Method == http.MethodGet || r.Method == http.MethodHead) &&
		r.URL.Path != "/api" && !strings.HasPrefix(r.URL.Path, "/api/") {
		h.ui.ServeHTTP(w, r)
		return
	}
	if _, path := h.paths.Handler(r); path != "" {
		w.Header().Set("Allow", strings.Join(h.methods[path], ", "))
		h.fail(w, "route", errMethod)
		return
	}
	h.fail(w, "route", fmt.Errorf("%w: no such API endpoint", auth.ErrNotFound))
}
