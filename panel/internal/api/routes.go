package api

import (
	"context"
	"fmt"
	"net/http"
	"slices"
	"strings"

	"github.com/1mishots/mimas/panel/internal/audit"
	"github.com/1mishots/mimas/panel/internal/auth"
)

// access says who may call a route (ADR-0023 п.2). The route table below is
// the only place the server decides it; tests compare the table with their
// own expectation and call every route with every role.
type access struct {
	public  bool        // no credential (setup, login)
	roles   []auth.Role // administrator sessions with one of these roles
	tokens  string      // API tokens: "" none, anyToken every token, otherwise the scope required
	confirm bool        // dangerous: needs a fresh TOTP confirmation of the session (п.16)
	// stages a session may be in; nil is a full session only (ADR-0023
	// п.10–11). A restricted session reaches only a route that lists its stage.
	stages []auth.Stage
}

const anyToken = "*"

type route struct {
	pattern string
	access
	handle http.HandlerFunc
}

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
		{"POST /api/v1/setup", access{public: true}, h.setup},
		{"POST /api/v1/sessions", access{public: true}, h.login},
		{"DELETE /api/v1/sessions/current", access{roles: everyRole, stages: everyStage}, h.logout},
		{"POST /api/v1/sessions/current/second-factor", access{roles: everyRole, stages: secondFactor}, h.secondFactor},
		{"POST /api/v1/sessions/current/confirmation", access{roles: everyRole}, h.confirmSession},
		{"GET /api/v1/whoami", access{roles: everyRole, tokens: anyToken, stages: everyStage}, h.whoami},
		{"PUT /api/v1/me/password", access{roles: everyRole}, h.changePassword},
		{"GET /api/v1/me/totp", access{roles: everyRole}, h.totpStatus},
		{"POST /api/v1/me/totp/enrollment", access{roles: everyRole, stages: enrolling, confirm: true}, h.startEnrollment},
		{"POST /api/v1/me/totp/enrollment/confirm", access{roles: everyRole, stages: enrolling}, h.confirmEnrollment},
		{"POST /api/v1/me/totp/disable", access{roles: everyRole}, h.disableTOTP},
		{"POST /api/v1/me/recovery-codes", access{roles: everyRole, confirm: true}, h.replaceRecoveryCodes},
		{"GET /api/v1/admins", access{roles: administrators}, h.listAdmins},
		{"POST /api/v1/admins", access{roles: administrators, confirm: true}, h.createAdmin},
		{"PATCH /api/v1/admins/{id}", access{roles: administrators, confirm: true}, h.updateAdmin},
		{"POST /api/v1/api-tokens", access{roles: administrators, confirm: true}, h.createToken},
		{"GET /api/v1/api-tokens", access{roles: administrators}, h.listTokens},
		{"DELETE /api/v1/api-tokens/{id}", access{roles: administrators, confirm: true}, h.revokeToken},
		{"GET /api/v1/users", access{roles: everyRole, tokens: auth.ScopeUsersRead}, h.listUsers},
		{"GET /api/v1/audit", access{roles: everyRole}, h.listAudit},
		{"POST /api/v1/audit/export", access{roles: administrators, confirm: true}, h.exportAudit},
		{"PUT /api/v1/entitlements/{external_id}", access{tokens: auth.ScopeEntitlementsWrite}, h.putEntitlement},
		{"GET /api/v1/entitlements/{external_id}", access{tokens: auth.ScopeEntitlementsRead}, h.getEntitlement},
		{"GET /api/v1/entitlements", access{tokens: auth.ScopeEntitlementsRead}, h.listEntitlements},
		{"GET /api/v1/entitlements/{external_id}/usage", access{tokens: auth.ScopeEntitlementsRead}, h.entitlementUsage},
		{"POST /api/v1/nodes", access{roles: nodeWriters}, h.control(h.createNode)},
		{"GET /api/v1/nodes", access{roles: everyRole}, h.control(h.listNodes)},
		{"POST /api/v1/nodes/{id}/enrollment-tokens", access{roles: nodeWriters}, h.control(h.enrollmentToken)},
		{"DELETE /api/v1/nodes/{id}/certificate", access{roles: nodeWriters}, h.control(h.revokeNodeCertificate)},
		{"POST /api/v1/nodes/{id}/commands", access{roles: nodeWriters}, h.control(h.enqueueCommand)},
		{"GET /api/v1/nodes/{id}/commands", access{roles: everyRole}, h.control(h.listCommands)},
		{"POST /api/v1/nodes/{id}/commands/{command_id}/resolve", access{roles: administrators, confirm: true}, h.control(h.resolveCommand)},
		{"GET /api/v1/nodes/{id}/access", access{roles: everyRole}, h.control(h.nodeAccess)},
	}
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

// guard checks, in order: who calls (401), the session's stage (403
// second_factor_required or totp_enrollment_required), whether the route
// allows that role or token (403 forbidden), and a confirmation for a
// dangerous route (403 confirmation_required). Nothing runs before all pass.
func (h *handler) guard(rt route) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if rt.public {
			rt.handle(w, r)
			return
		}
		p, err := h.credentials(r)
		if err != nil {
			h.fail(w, "authenticate", err)
			return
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
// 405 with Allow for a known path, 404 otherwise.
func (h *handler) notFound(w http.ResponseWriter, r *http.Request) {
	if _, path := h.paths.Handler(r); path != "" {
		w.Header().Set("Allow", strings.Join(h.methods[path], ", "))
		h.fail(w, "route", errMethod)
		return
	}
	h.fail(w, "route", fmt.Errorf("%w: no such API endpoint", auth.ErrNotFound))
}
