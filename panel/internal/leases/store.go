// Package leases issues AuthorizationLeases (ADR-0013, MIM-NODE-006, A1
// step 8): a time-bounded permission for a node to serve a right, issued
// only by the panel and never renewed by the node itself (strict mode). A
// lease is issued only for an active, unexpired right of the node's Access
// State at its current version; its lifetime is the configured TTL, cut at
// the right's own validity. Everything else is refused with a reason.
package leases

import (
	"context"
	"errors"
	"fmt"
	"regexp"
	"slices"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/recovery"
)

// MaxRequests bounds one request; the node asks for the rest next time.
const MaxRequests = 256

// Reasons a lease is refused.
const (
	DeniedNotInAccessState = "not_in_access_state"
	DeniedSuspended        = "suspended"
	DeniedRevoked          = "revoked"
	DeniedExpired          = "expired"
	DeniedStaleVersion     = "stale_version"
)

var (
	ErrInvalid  = errors.New("invalid lease request")
	uuidPattern = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
)

// Request asks for a lease of a right at the version the node applied.
type Request struct {
	EntitlementID string `json:"entitlement_id"`
	Version       int64  `json:"version"`
}

// Lease is an issued permission.
type Lease struct {
	EntitlementID string    `json:"entitlement_id"`
	Version       int64     `json:"version"`
	IssuedAt      time.Time `json:"issued_at"`
	ExpiresAt     time.Time `json:"expires_at"`
}

// Denial is a refused request and its reason.
type Denial struct {
	EntitlementID string `json:"entitlement_id"`
	Reason        string `json:"reason"`
}

// Reply answers one request of a node.
type Reply struct {
	Epoch  int64    `json:"control_epoch"`
	TTL    int64    `json:"ttl_ms"`
	Leases []Lease  `json:"leases"`
	Denied []Denial `json:"denied"`
}

// Guard is a check run first in the transaction on a node's behalf
// (nodes.Store.Guard: current certificate and control epoch); nil checks
// nothing.
type Guard = func(ctx context.Context, tx pgx.Tx) error

type Store struct {
	pool *pgxpool.Pool
	ttl  time.Duration
}

// New returns a store issuing leases with lifetime ttl (the configured
// authorization_lease_ttl, ADR-0013: a parameter, not a constant).
func New(pool *pgxpool.Pool, ttl time.Duration) *Store { return &Store{pool: pool, ttl: ttl} }

// Issue answers a node's lease requests for its engine instance name.
func (s *Store) Issue(ctx context.Context, guard Guard, nodeID, instance string, requests []Request) (Reply, error) {
	if len(requests) > MaxRequests {
		return Reply{}, fmt.Errorf("%w: at most %d requests", ErrInvalid, MaxRequests)
	}
	for _, r := range requests {
		if !uuidPattern.MatchString(r.EntitlementID) || r.Version < 1 {
			return Reply{}, fmt.Errorf("%w: entitlement_id must be a lowercase UUID and version positive", ErrInvalid)
		}
	}
	// The rights in one order, so that issuers and revocations wait for one
	// another without a cycle; each right once.
	ordered := slices.Clone(requests)
	slices.SortFunc(ordered, func(a, b Request) int { return strings.Compare(a.EntitlementID, b.EntitlementID) })
	ordered = slices.CompactFunc(ordered, func(a, b Request) bool { return a.EntitlementID == b.EntitlementID })
	var reply Reply
	err := pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		reply = Reply{TTL: s.ttl.Milliseconds(), Leases: []Lease{}, Denied: []Denial{}}
		if guard != nil {
			if err := guard(ctx, tx); err != nil {
				return err
			}
		}
		// ADR-0024 п. 3: no lease is issued or renewed in recovery mode.
		if err := recovery.Refuse(ctx, tx); err != nil {
			return err
		}
		if err := recovery.RefusePending(ctx, tx, nodeID); err != nil {
			return err
		}
		if err := tx.QueryRow(ctx, `SELECT epoch FROM mimas.control_epoch`).Scan(&reply.Epoch); err != nil {
			return err
		}
		for _, r := range ordered {
			// FOR SHARE: a revocation of the right that commits first is
			// seen; one in progress is waited for and then seen (it updates
			// the row); one that starts later waits for this lease.
			var state string
			var version int64
			var validUntil *time.Time
			var granted bool
			err := tx.QueryRow(ctx, `SELECT e.state, e.version, e.valid_until, EXISTS (SELECT 1 FROM mimas.access_entries a
				JOIN mimas.engine_instances i ON i.id = a.engine_instance_id
				JOIN mimas.access_states s ON s.engine_instance_id = i.id AND s.recovery_snapshot IS NULL
				WHERE i.node_id = $2 AND i.name = $3 AND a.entitlement_id = e.id AND a.entry IS NOT NULL)
				FROM mimas.entitlements e WHERE e.id = $1 FOR SHARE OF e`, r.EntitlementID, nodeID, instance).
				Scan(&state, &version, &validUntil, &granted)
			if errors.Is(err, pgx.ErrNoRows) {
				reply.Denied = append(reply.Denied, Denial{r.EntitlementID, DeniedNotInAccessState})
				continue
			}
			if err != nil {
				return err
			}
			// The time after any lock wait, from a separate statement
			// (Codex review of PR #27).
			var now time.Time
			if err := tx.QueryRow(ctx, `SELECT clock_timestamp()`).Scan(&now); err != nil {
				return err
			}
			switch {
			case state == "revoked":
				reply.Denied = append(reply.Denied, Denial{r.EntitlementID, DeniedRevoked})
				continue
			case state != "active":
				reply.Denied = append(reply.Denied, Denial{r.EntitlementID, DeniedSuspended})
				continue
			case r.Version != version:
				reply.Denied = append(reply.Denied, Denial{r.EntitlementID, DeniedStaleVersion})
				continue
			case !granted:
				reply.Denied = append(reply.Denied, Denial{r.EntitlementID, DeniedNotInAccessState})
				continue
			case validUntil != nil && !validUntil.After(now):
				reply.Denied = append(reply.Denied, Denial{r.EntitlementID, DeniedExpired})
				continue
			}
			expires := now.Add(s.ttl)
			if validUntil != nil && validUntil.Before(expires) {
				expires = *validUntil
			}
			l := Lease{EntitlementID: r.EntitlementID, Version: version, IssuedAt: now.UTC(), ExpiresAt: expires.UTC()}
			if _, err := tx.Exec(ctx, `INSERT INTO mimas.authorization_leases (node_id, entitlement_id, entitlement_version,
				control_epoch, issued_at, expires_at) VALUES ($1, $2, $3, $4, $5, $6)
				ON CONFLICT (node_id, entitlement_id) DO UPDATE SET entitlement_version = EXCLUDED.entitlement_version,
				control_epoch = EXCLUDED.control_epoch, issued_at = EXCLUDED.issued_at, expires_at = EXCLUDED.expires_at`,
				nodeID, l.EntitlementID, l.Version, reply.Epoch, l.IssuedAt, l.ExpiresAt); err != nil {
				return err
			}
			reply.Leases = append(reply.Leases, l)
		}
		return nil
	})
	if err != nil {
		return Reply{}, err
	}
	return reply, nil
}
