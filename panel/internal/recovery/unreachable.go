package recovery

import (
	"context"
	"errors"
	"fmt"
	"regexp"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"

	"github.com/1mishots/mimas/panel/internal/alerts"
	"github.com/1mishots/mimas/panel/internal/audit"
)

var (
	// ErrNotActive: the panel is not in recovery mode; there is nothing to
	// declare.
	ErrNotActive = errors.New("the panel is not in recovery mode: there is nothing to reconcile")
	// ErrTooEarly: a node is declared unreachable in phase 2 only, after the
	// EpochAdvance is accepted (ADR-0024 п. 7).
	ErrTooEarly = errors.New("the panel must first accept the EpochAdvance")
	// ErrInvalid: the request is malformed.
	ErrInvalid = errors.New("invalid recovery request")
	// ErrNoNode: there is no such node.
	ErrNoNode = errors.New("not found: no such node")
)

// MaxReason is the longest reason of a declaration, in characters.
const MaxReason = 500

var uuidPattern = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)

// Unreachable is a declaration as the recovery report shows it.
type Unreachable struct {
	Reason     string    `json:"reason"`
	DeclaredBy string    `json:"declared_by"`
	DeclaredAt time.Time `json:"declared_at"`
	// LeasesUntil is the strict term of the node's leases (ADR-0013): until
	// then the node may still let its users in. Nil when it had none.
	LeasesUntil *time.Time `json:"leases_until"`
	// UncertainRights is how many rights the node served; their usage became
	// uncertain.
	UncertainRights int `json:"uncertain_rights"`
}

// Declaration is the result of DeclareUnreachable.
type Declaration struct {
	NodeID    string `json:"node_id"`
	RestoreID string `json:"restore_id"`
	Unreachable
	// Already: the node was declared in this restore before; nothing changed
	// and the first declaration is returned.
	Already bool `json:"already"`
}

// DeclareUnreachable declares in phase 2 of the current restore that a node
// stays silent (ADR-0024 п. 7, A2 step 9ж). The node's usage the panel did
// not receive is unknown: every right the node serves becomes uncertain,
// never free. Its leases stay valid until their strict term, which the
// declaration records and returns; the node stays isolated until it comes
// back and reconciles. The declaration is audited and raised in "needs
// attention". Once per node and restore: a repeat changes nothing.
func DeclareUnreachable(ctx context.Context, db audit.Beginner, nodeID, adminID, reason string) (Declaration, error) {
	d := Declaration{NodeID: nodeID}
	switch {
	case !uuidPattern.MatchString(nodeID):
		return d, fmt.Errorf("%w: id must be the id of a node", ErrInvalid)
	case strings.TrimSpace(reason) == "" || len([]rune(reason)) > MaxReason:
		return d, fmt.Errorf("%w: reason must be 1-%d characters", ErrInvalid, MaxReason)
	}
	err := pgx.BeginFunc(ctx, db, func(tx pgx.Tx) error {
		// Serialize with recovery_finish before reading the mark. An
		// in-flight declaration must not commit after the mode has ended.
		if _, err := tx.Exec(ctx, `SELECT epoch FROM mimas.control_epoch FOR SHARE`); err != nil {
			return err
		}
		var phase int
		err := tx.QueryRow(ctx, `SELECT restore_id::text, phase FROM mimas.recovery_mode`).Scan(&d.RestoreID, &phase)
		if errors.Is(err, pgx.ErrNoRows) {
			return ErrNotActive
		}
		if err != nil {
			return err
		}
		if phase < 2 {
			return ErrTooEarly
		}
		var exists bool
		if err := tx.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM mimas.nodes WHERE id = $1)`, nodeID).Scan(&exists); err != nil {
			return err
		}
		if !exists {
			return ErrNoNode
		}
		var rights int
		if err := tx.QueryRow(ctx, `SELECT (SELECT max(expires_at) FROM mimas.authorization_leases WHERE node_id = $1),
			(SELECT count(DISTINCT a.entitlement_id) FROM mimas.access_entries a
				JOIN mimas.engine_instances i ON i.id = a.engine_instance_id WHERE i.node_id = $1)`, nodeID).
			Scan(&d.LeasesUntil, &rights); err != nil {
			return err
		}
		// The declaration first: a second one waits here for the first and
		// then finds it.
		err = tx.QueryRow(ctx, `INSERT INTO mimas.unreachable_nodes (restore_id, node_id, reason, declared_by, leases_until, uncertain_rights)
			VALUES ($1, $2, $3, $4, $5, $6) ON CONFLICT (restore_id, node_id) DO NOTHING RETURNING declared_at`,
			d.RestoreID, nodeID, reason, adminID, d.LeasesUntil, rights).Scan(&d.DeclaredAt)
		if errors.Is(err, pgx.ErrNoRows) {
			d.Already = true
			return tx.QueryRow(ctx, `SELECT reason, declared_by::text, declared_at, leases_until, uncertain_rights
				FROM mimas.unreachable_nodes WHERE restore_id = $1 AND node_id = $2`, d.RestoreID, nodeID).
				Scan(&d.Reason, &d.DeclaredBy, &d.DeclaredAt, &d.LeasesUntil, &d.UncertainRights)
		}
		if err != nil {
			return err
		}
		d.Reason, d.DeclaredBy, d.UncertainRights = reason, adminID, rights
		// The ledger rows in one order, as a delivery locks them.
		if _, err := tx.Exec(ctx, `INSERT INTO mimas.quota_ledger (entitlement_id, uncertain)
			SELECT DISTINCT a.entitlement_id, true FROM mimas.access_entries a
				JOIN mimas.engine_instances i ON i.id = a.engine_instance_id WHERE i.node_id = $1 ORDER BY 1
			ON CONFLICT (entitlement_id) DO UPDATE SET uncertain = true, updated_at = now()`, nodeID); err != nil {
			return err
		}
		until := "none"
		if d.LeasesUntil != nil {
			until = d.LeasesUntil.UTC().Format(time.RFC3339)
		}
		if err := audit.Record(ctx, tx, audit.Event{Action: "node.declared_unreachable", TargetKind: "node", TargetID: nodeID,
			Details: map[string]any{"restore_id": d.RestoreID, "reason": reason, "leases_until": until, "uncertain_rights": rights}}); err != nil {
			return err
		}
		return alerts.Raise(ctx, tx, alerts.Alert{Code: alerts.CodeNodeUnreachable, ResourceKind: "node", ResourceID: nodeID,
			Details: map[string]string{"restore_id": d.RestoreID, "leases_until": until, "uncertain_rights": fmt.Sprint(rights)}})
	})
	if err != nil {
		return Declaration{NodeID: nodeID}, err
	}
	d.DeclaredAt = d.DeclaredAt.UTC()
	if d.LeasesUntil != nil {
		t := d.LeasesUntil.UTC()
		d.LeasesUntil = &t
	}
	return d, nil
}
