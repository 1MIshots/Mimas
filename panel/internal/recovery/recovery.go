// Package recovery reads the recovery mode mark of the panel (ADR-0024,
// A2 step 8). After a restore from a backup the panel hands nothing out —
// no Access State, no AuthorizationLease, no command, no enrollment — until
// the epoch is advanced and the nodes and the rights are reconciled (step 9).
//
// The mark is one row of mimas.recovery_mode. Only restore, working as the
// owner of the schema, writes it, in the transaction that brings back the
// data. The application cannot delete it directly. Only the owner's
// recovery_finish function can lift it after all checks pass.
package recovery

import (
	"context"
	"errors"
	"time"

	"github.com/jackc/pgx/v5"
)

// ErrActive refuses what would hand something out while the panel is in
// recovery mode.
var ErrActive = errors.New("the panel is in recovery mode after a restore: nothing is handed out until the reconciliation")

// Querier is a transaction or a pool.
type Querier interface {
	QueryRow(ctx context.Context, sql string, args ...any) pgx.Row
}

// Refuse returns ErrActive while the mark is present. It runs inside the
// transaction that hands something out, so the decision and the handing out
// see the same state (ADR-0024 п. 3).
func Refuse(ctx context.Context, q Querier) error {
	var active bool
	if err := q.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM mimas.recovery_mode)`).Scan(&active); err != nil {
		return err
	}
	if active {
		return ErrActive
	}
	return nil
}

// Mark is the recovery mode mark.
type Mark struct {
	RestoreID       string    `json:"restore_id"`
	BackupSHA256    string    `json:"backup_sha256"`
	BackupCreatedAt time.Time `json:"backup_created_at"`
	Phase           int       `json:"phase"`
	StartedAt       time.Time `json:"started_at"`
}

// Current returns the mark, or nil when the panel is not in recovery mode.
func Current(ctx context.Context, q Querier) (*Mark, error) {
	var m Mark
	err := q.QueryRow(ctx, `SELECT restore_id::text, backup_sha256, backup_created_at, phase, started_at
		FROM mimas.recovery_mode`).Scan(&m.RestoreID, &m.BackupSHA256, &m.BackupCreatedAt, &m.Phase, &m.StartedAt)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	return &m, nil
}
