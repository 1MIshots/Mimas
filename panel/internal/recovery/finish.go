package recovery

import (
	"context"
	"errors"
	"fmt"

	"github.com/jackc/pgx/v5"

	"github.com/1mishots/mimas/panel/internal/audit"
)

var (
	ErrMismatch   = errors.New("the recovery report belongs to a different restore")
	ErrIncomplete = errors.New("node or rights reconciliation is incomplete")
)

// Checks uses the same unpaginated predicates as recovery_finish. A read
// is advisory only. Finish always checks again under the database locks.
type Checks struct {
	EpochReady          bool  `json:"epoch_ready"`
	PendingNodes        int64 `json:"pending_nodes"`
	PendingRights       int64 `json:"pending_rights"`
	PendingIntegrations int64 `json:"pending_integrations"`
}

func Progress(ctx context.Context, q Querier, restore string) (*Checks, error) {
	var c Checks
	if err := q.QueryRow(ctx, `SELECT epoch_ready, pending_nodes, pending_rights, pending_integrations
		FROM mimas.recovery_checks($1)`, restore).Scan(
		&c.EpochReady, &c.PendingNodes, &c.PendingRights, &c.PendingIntegrations); err != nil {
		return nil, err
	}
	return &c, nil
}

// Finish binds the Administrator's decision to the restore on screen.
// Failure to write the audit event rolls back the entire transition.
func Finish(ctx context.Context, db audit.Beginner, restore string) error {
	if !uuidPattern.MatchString(restore) {
		return fmt.Errorf("%w: restore_id must be a lowercase UUID", ErrInvalid)
	}
	return pgx.BeginFunc(ctx, db, func(tx pgx.Tx) error {
		var result string
		if err := tx.QueryRow(ctx, `SELECT mimas.recovery_finish($1)`, restore).Scan(&result); err != nil {
			return err
		}
		switch result {
		case "not_in_recovery":
			return ErrNotActive
		case "restore_mismatch":
			return ErrMismatch
		case "epoch_not_advanced":
			return ErrTooEarly
		case "recovery_incomplete":
			return ErrIncomplete
		case "finished":
			return audit.Record(ctx, tx, audit.Event{Action: "panel.recovery_finished", TargetKind: "panel", TargetID: restore,
				Details: map[string]any{"restore_id": restore}})
		default:
			return fmt.Errorf("unexpected recovery finish result %q", result)
		}
	})
}

// RefusePending keeps commands and leases closed for a returning node
// until it has reconciled and acknowledged every recovery snapshot.
func RefusePending(ctx context.Context, tx pgx.Tx, nodeID string) error {
	var pending bool
	err := tx.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM mimas.nodes WHERE id = $1 AND pending_restore IS NOT NULL)`, nodeID).Scan(&pending)
	if err != nil {
		return err
	}
	if pending {
		return ErrActive
	}
	return nil
}

// AllowSnapshot serializes recovery pulls and ACKs with a returning
// node's hello. Usage can still arrive while delivery is blocked.
func AllowSnapshot(ctx context.Context, tx pgx.Tx, nodeID string) (bool, error) {
	var restore string
	err := tx.QueryRow(ctx, `SELECT pending_restore::text FROM mimas.nodes
		WHERE id = $1 AND pending_restore IS NOT NULL FOR UPDATE`, nodeID).Scan(&restore)
	if errors.Is(err, pgx.ErrNoRows) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	var ready bool
	if err := tx.QueryRow(ctx, `SELECT mimas.recovery_node_ready($1, $2)`, restore, nodeID).Scan(&ready); err != nil {
		return false, err
	}
	if !ready {
		return false, ErrActive
	}
	return true, nil
}
