package recovery

import (
	"context"
	"crypto/ed25519"
	"errors"
	"fmt"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"

	"github.com/1mishots/mimas/panel/internal/audit"
	"github.com/1mishots/mimas/panel/internal/epochadvance"
)

// ErrAdvanceRefused refuses an EpochAdvance; the error says why.
var ErrAdvanceRefused = errors.New("epoch advance refused")

// AdvanceEpoch accepts a signed EpochAdvance (ADR-0024 п. 4; A2 step 9г):
// the panel's epoch becomes to_epoch and recovery mode moves to phase 2.
//
// Here the panel checks what only it knows: the signature with the
// recovery public key, the format, the validity at now and that panel_id
// names this panel. The function mimas.recovery_accept_advance of the
// schema owner (migrations 28, 29) checks the rest in the same transaction
// as the change: recovery mode in phase 1, this restore and copy,
// from_epoch, to_epoch above every known epoch, not_after, a nonce never
// accepted. It keeps the signed file for the nodes (A2 step 9д).
// Accepted and refused advances are audited.
func AdvanceEpoch(ctx context.Context, db audit.Beginner, key ed25519.PublicKey, panelID string, signed []byte,
	now time.Time) (epochadvance.Advance, error) {
	a, err := accept(ctx, db, key, panelID, signed, now)
	if err != nil {
		if errors.Is(err, ErrAdvanceRefused) {
			details := map[string]any{"why": err.Error()}
			if a.RestoreID != "" {
				details["restore_id"], details["from_epoch"], details["to_epoch"] = a.RestoreID, a.FromEpoch, a.ToEpoch
			}
			if aerr := audit.RecordAlone(ctx, db, audit.Event{Action: "panel.epoch_advance", TargetKind: "panel", Outcome: "refused",
				Details: details}); aerr != nil {
				return epochadvance.Advance{}, aerr
			}
		}
		return epochadvance.Advance{}, err
	}
	return a, nil
}

// accept returns the advance it checked, also when the database refused it
// (for the audit record).
func accept(ctx context.Context, db audit.Beginner, key ed25519.PublicKey, panelID string, signed []byte,
	now time.Time) (epochadvance.Advance, error) {
	a, err := epochadvance.Verify(key, signed, now)
	if err != nil {
		return epochadvance.Advance{}, fmt.Errorf("%w: %v", ErrAdvanceRefused, err)
	}
	if a.PanelID != panelID {
		return a, fmt.Errorf("%w: signed for another panel (panel_id differs)", ErrAdvanceRefused)
	}
	issued, _ := time.Parse(epochadvance.TimeLayout, a.IssuedAt)
	notAfter, _ := time.Parse(epochadvance.TimeLayout, a.NotAfter)
	err = pgx.BeginFunc(ctx, db, func(tx pgx.Tx) error {
		if _, err := tx.Exec(ctx, `SELECT mimas.recovery_accept_advance($1, $2, $3, $4, $5, $6, $7, $8, $9)`,
			a.RestoreID, a.BackupSHA256, a.FromEpoch, a.ToEpoch, a.Nonce, issued, notAfter, a.Reason, string(signed)); err != nil {
			return refusal(err)
		}
		return audit.Record(ctx, tx, audit.Event{Action: "panel.epoch_advance", TargetKind: "panel", Outcome: "accepted",
			Details: map[string]any{"restore_id": a.RestoreID, "from_epoch": a.FromEpoch, "to_epoch": a.ToEpoch, "nonce": a.Nonce,
				"reason": a.Reason}})
	})
	return a, err
}

// PendingAdvance returns the signed file of the EpochAdvance accepted for
// the current restore, or "" (A2 step 9д): a node still at the old epoch
// gets it, and only it, and checks it itself. An advance is accepted in the
// transaction that moves the restore to phase 2, so one exists exactly in
// phase 2; an advance of an earlier restore is never handed out.
func PendingAdvance(ctx context.Context, q Querier) (string, error) {
	var signed string
	err := q.QueryRow(ctx, `SELECT coalesce(a.signed, '') FROM mimas.recovery_mode m
		JOIN mimas.epoch_advances a ON a.restore_id = m.restore_id`).Scan(&signed)
	if errors.Is(err, pgx.ErrNoRows) {
		return "", nil
	}
	return signed, err
}

// refusal turns the function's refusals into ErrAdvanceRefused; any other
// database error stays as it is.
func refusal(err error) error {
	var pg *pgconn.PgError
	switch {
	case !errors.As(err, &pg):
		return err
	case pg.Code == "P0001" && strings.HasPrefix(pg.Message, "epoch advance: "):
		return fmt.Errorf("%w: %s", ErrAdvanceRefused, strings.TrimPrefix(pg.Message, "epoch advance: "))
	case pg.Code == "23505" && pg.ConstraintName == "epoch_advances_pkey":
		return fmt.Errorf("%w: the nonce was already used by an accepted advance", ErrAdvanceRefused)
	}
	return err
}
