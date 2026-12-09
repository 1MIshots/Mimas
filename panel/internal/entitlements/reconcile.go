package entitlements

import (
	"context"
	"errors"
	"fmt"
	"regexp"

	"github.com/jackc/pgx/v5"

	"github.com/1mishots/mimas/panel/internal/audit"
)

// The reconciliation of rights with the bot after a restore (ADR-0024 п. 7,
// п. 7а, A2 step 9е). It is complete when every right of the integration
// that is not revoked in the panel has, in the current restore, an applied
// event of the bot or the bot's explicit confirmation. A repeat of a right
// the panel already has is stale and confirms nothing: stale means only
// "the panel has no less", not "the same".

// Results of one confirmed right.
const (
	// ReconcileConfirmed: the version and the state are the panel's.
	ReconcileConfirmed = "confirmed"
	// ReconcileUpdate: the bot has a newer version (or the panel has none):
	// it sends the right with PUT.
	ReconcileUpdate = "update_required"
	// ReconcileConflict: the panel has a newer version, or another state at
	// the same version; the right stays unreconciled.
	ReconcileConflict = "conflict"
	// MaxConfirm rights in one confirmation; IncompletePage rights are
	// named in a refused completion.
	MaxConfirm     = 500
	IncompletePage = 100
)

var (
	// ErrNotInRecovery: the panel is not in recovery mode; there is nothing to reconcile.
	ErrNotInRecovery = errors.New("the panel is not in recovery mode: there is nothing to reconcile")
	// ErrRestoreMismatch: the request names another restore.
	ErrRestoreMismatch = errors.New("restore_id is not the panel's current restore")
	// ErrTooEarly: "reconciliation complete" before the EpochAdvance is accepted.
	ErrTooEarly = errors.New("the reconciliation is completed in phase 2 only, after the EpochAdvance is accepted")
)

var uuidPattern = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)

// Claim is the bot's view of one right.
type Claim struct {
	ExternalID string `json:"external_id"`
	Version    int64  `json:"version"`
	State      string `json:"state"`
}

// Verdict answers one claim with the panel's version and state (none when
// the panel has no such right).
type Verdict struct {
	ExternalID string  `json:"external_id"`
	Result     string  `json:"result"`
	Version    *int64  `json:"version"`
	State      *string `json:"state"`
}

// Unreconciled is a right of the integration left to reconcile.
type Unreconciled struct {
	ExternalID string `json:"external_id"`
	Version    int64  `json:"version"`
}

// IncompleteError refuses "reconciliation complete": Count rights are left,
// First names the first of them in external_id order.
type IncompleteError struct {
	Count int64
	First []Unreconciled
}

func (e *IncompleteError) Error() string {
	return fmt.Sprintf("%d rights of the integration are not reconciled in this restore", e.Count)
}

// Status of the integration's reconciliation in recovery mode.
type Status struct {
	RecoveryMode bool   `json:"recovery_mode"`
	RestoreID    string `json:"restore_id,omitempty"`
	Phase        int    `json:"phase,omitempty"`
	Unreconciled int64  `json:"unreconciled"`
	Completed    bool   `json:"completed"`
}

// mode reads the recovery mark: ErrNotInRecovery without it, and
// ErrRestoreMismatch when restoreID is given and differs.
func mode(ctx context.Context, tx pgx.Tx, restoreID string) (string, int, error) {
	var current string
	var phase int
	err := tx.QueryRow(ctx, `SELECT restore_id::text, phase FROM mimas.recovery_mode`).Scan(&current, &phase)
	if errors.Is(err, pgx.ErrNoRows) {
		return "", 0, ErrNotInRecovery
	}
	if err != nil {
		return "", 0, err
	}
	if restoreID != "" && restoreID != current {
		return "", 0, ErrRestoreMismatch
	}
	return current, phase, nil
}

// markApplied records an applied event of the bot as a reconciliation mark
// of the current restore; outside recovery mode it does nothing.
func markApplied(ctx context.Context, tx pgx.Tx, id string, version int64) error {
	_, err := tx.Exec(ctx, `INSERT INTO mimas.reconciled_rights (restore_id, entitlement_id, how, version)
		SELECT restore_id, $1, 'event', $2 FROM mimas.recovery_mode ON CONFLICT (restore_id, entitlement_id) DO NOTHING`, id, version)
	return err
}

func validRestore(restoreID string) error {
	if !uuidPattern.MatchString(restoreID) {
		return fmt.Errorf("%w: restore_id must be a lowercase uuid", ErrInvalid)
	}
	return nil
}

// Confirm compares the bot's claims with the integration's rights and marks
// each one that matches as reconciled in the current restore. It is
// accepted in both phases of recovery mode.
func (s *Store) Confirm(ctx context.Context, integration, restoreID string, claims []Claim) ([]Verdict, error) {
	if err := validRestore(restoreID); err != nil {
		return nil, err
	}
	if len(claims) == 0 || len(claims) > MaxConfirm {
		return nil, fmt.Errorf("%w: from 1 to %d rights in one confirmation", ErrInvalid, MaxConfirm)
	}
	seen := map[string]bool{}
	for _, c := range claims {
		switch {
		case !keyPattern.MatchString(c.ExternalID):
			return nil, fmt.Errorf("%w: external_id must match %s", ErrInvalid, keyPattern)
		case seen[c.ExternalID]:
			return nil, fmt.Errorf("%w: right %s is named twice", ErrInvalid, c.ExternalID)
		case c.Version < 1:
			return nil, fmt.Errorf("%w: version must be positive", ErrInvalid)
		case c.State != StateActive && c.State != StateSuspended && c.State != StateRevoked:
			return nil, fmt.Errorf("%w: state must be active, suspended or revoked", ErrInvalid)
		}
		seen[c.ExternalID] = true
	}
	var verdicts []Verdict
	err := pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		verdicts = make([]Verdict, 0, len(claims))
		current, _, err := mode(ctx, tx, restoreID)
		if err != nil {
			return err
		}
		confirmed := 0
		for _, c := range claims {
			v := Verdict{ExternalID: c.ExternalID}
			var id, state string
			var version int64
			// A right that changes meanwhile waits: the event locks it for update.
			err := tx.QueryRow(ctx, `SELECT id, version, state FROM mimas.entitlements WHERE integration = $1 AND external_id = $2
				FOR SHARE`, integration, c.ExternalID).Scan(&id, &version, &state)
			switch {
			case errors.Is(err, pgx.ErrNoRows):
				v.Result = ReconcileUpdate
				verdicts = append(verdicts, v)
				continue
			case err != nil:
				return err
			}
			v.Version, v.State = &version, &state
			switch {
			case c.Version > version:
				v.Result = ReconcileUpdate
			case c.Version < version || c.State != state:
				v.Result = ReconcileConflict
			default:
				v.Result = ReconcileConfirmed
				confirmed++
				if _, err := tx.Exec(ctx, `INSERT INTO mimas.reconciled_rights (restore_id, entitlement_id, how, version)
					VALUES ($1, $2, 'confirmed', $3) ON CONFLICT (restore_id, entitlement_id) DO NOTHING`, current, id, version); err != nil {
					return err
				}
			}
			verdicts = append(verdicts, v)
		}
		return audit.Record(ctx, tx, audit.Event{Action: "reconciliation.confirm", TargetKind: "integration", TargetID: integration,
			Details: map[string]any{"restore_id": current, "rights": len(claims), "confirmed": confirmed}})
	})
	if err != nil {
		return nil, err
	}
	return verdicts, nil
}

const unreconciledWhere = `FROM mimas.entitlements e WHERE e.integration = $1 AND e.state IN ('active', 'suspended')
	AND NOT EXISTS (SELECT 1 FROM mimas.reconciled_rights r WHERE r.restore_id = $2::uuid AND r.entitlement_id = e.id)`

func countUnreconciled(ctx context.Context, tx pgx.Tx, integration, restoreID string) (int64, error) {
	var n int64
	err := tx.QueryRow(ctx, `SELECT count(*) `+unreconciledWhere, integration, restoreID).Scan(&n)
	return n, err
}

// Complete accepts the bot's "reconciliation complete" in phase 2 when no
// right of the integration is left unreconciled; otherwise it returns an
// *IncompleteError. A repeated completion changes nothing.
func (s *Store) Complete(ctx context.Context, integration, restoreID string) error {
	if err := validRestore(restoreID); err != nil {
		return err
	}
	return pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		current, phase, err := mode(ctx, tx, restoreID)
		if err != nil {
			return err
		}
		if phase != 2 {
			return ErrTooEarly
		}
		n, err := countUnreconciled(ctx, tx, integration, current)
		if err != nil {
			return err
		}
		if n > 0 {
			rows, err := tx.Query(ctx, `SELECT e.external_id, e.version `+unreconciledWhere+` ORDER BY e.external_id LIMIT $3`,
				integration, current, IncompletePage)
			if err != nil {
				return err
			}
			first, err := pgx.CollectRows(rows, pgx.RowToStructByPos[Unreconciled])
			if err != nil {
				return err
			}
			return &IncompleteError{Count: n, First: first}
		}
		tag, err := tx.Exec(ctx, `INSERT INTO mimas.reconciliation_completions (restore_id, integration) VALUES ($1, $2)
			ON CONFLICT (restore_id, integration) DO NOTHING`, current, integration)
		if err != nil || tag.RowsAffected() == 0 {
			return err
		}
		return audit.Record(ctx, tx, audit.Event{Action: "reconciliation.completed", TargetKind: "integration", TargetID: integration,
			Details: map[string]any{"restore_id": current}})
	})
}

// ReconcileStatus is the integration's reconciliation in the current restore.
func (s *Store) ReconcileStatus(ctx context.Context, integration string) (Status, error) {
	var st Status
	err := pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		st = Status{}
		current, phase, err := mode(ctx, tx, "")
		if errors.Is(err, ErrNotInRecovery) {
			return nil
		}
		if err != nil {
			return err
		}
		st.RecoveryMode, st.RestoreID, st.Phase = true, current, phase
		if st.Unreconciled, err = countUnreconciled(ctx, tx, integration, current); err != nil {
			return err
		}
		return tx.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM mimas.reconciliation_completions WHERE restore_id = $1 AND integration = $2)`,
			current, integration).Scan(&st.Completed)
	})
	return st, err
}

// ErrRightChanged refuses a hand confirmation of a right that is not as the
// Administrator saw it: another version, or revoked meanwhile.
var ErrRightChanged = errors.New("the right is not as it was seen")

// maxHandReason is the longest reason of a hand confirmation, in characters.
const maxHandReason = 500

// PendingRight is an unreconciled right as an Administrator sees it.
type PendingRight struct {
	ID          string `json:"id"`
	Integration string `json:"integration"`
	ExternalID  string `json:"external_id"`
	UserHandle  string `json:"user_handle"`
	Version     int64  `json:"version"`
	State       string `json:"state"`
}

const pendingWhere = `FROM mimas.entitlements e JOIN mimas.users u ON u.id = e.user_id
	WHERE e.source = 'external' AND e.state IN ('active', 'suspended')
	AND NOT EXISTS (SELECT 1 FROM mimas.reconciled_rights r WHERE r.restore_id = $1::uuid AND r.entitlement_id = e.id)`

// Pending lists the unreconciled rights of every integration in the
// current restore, by id after after, and how many there are in all.
func (s *Store) Pending(ctx context.Context, after string, limit int) ([]PendingRight, int64, error) {
	if after != "" && !uuidPattern.MatchString(after) {
		return nil, 0, fmt.Errorf("%w: after must be the id of a right", ErrInvalid)
	}
	var list []PendingRight
	var total int64
	err := pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		current, _, err := mode(ctx, tx, "")
		if err != nil {
			return err
		}
		if err := tx.QueryRow(ctx, `SELECT count(*) `+pendingWhere, current).Scan(&total); err != nil {
			return err
		}
		rows, err := tx.Query(ctx, `SELECT e.id::text, e.integration, e.external_id, u.handle, e.version, e.state `+pendingWhere+`
			AND ($2 = '' OR e.id > $2::uuid) ORDER BY e.id LIMIT $3`, current, after, limit)
		if err != nil {
			return err
		}
		list, err = pgx.CollectRows(rows, pgx.RowToStructByPos[PendingRight])
		return err
	})
	if err != nil {
		return nil, 0, err
	}
	return list, total, nil
}

// ConfirmByHand marks one right as reconciled in the current restore by an
// Administrator who saw it at version and gives a reason. It reports
// whether the right was reconciled already; then nothing changes.
func (s *Store) ConfirmByHand(ctx context.Context, id string, version int64, reason string) (already bool, err error) {
	switch {
	case !uuidPattern.MatchString(id):
		return false, fmt.Errorf("%w: id must be the id of a right", ErrInvalid)
	case version < 1:
		return false, fmt.Errorf("%w: version must be the version of the right as seen", ErrInvalid)
	case reason == "" || len([]rune(reason)) > maxHandReason:
		return false, fmt.Errorf("%w: reason must be 1-%d characters", ErrInvalid, maxHandReason)
	}
	err = pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		current, _, err := mode(ctx, tx, "")
		if err != nil {
			return err
		}
		var integration, externalID, state string
		var have int64
		err = tx.QueryRow(ctx, `SELECT integration, external_id, version, state FROM mimas.entitlements
			WHERE id = $1 AND source = 'external' FOR SHARE`, id).Scan(&integration, &externalID, &have, &state)
		if errors.Is(err, pgx.ErrNoRows) {
			return ErrNotFound
		}
		if err != nil {
			return err
		}
		if have != version {
			return fmt.Errorf("%w: the right is at version %d", ErrRightChanged, have)
		}
		if state == StateRevoked {
			return fmt.Errorf("%w: the right is revoked and needs no reconciliation", ErrRightChanged)
		}
		tag, err := tx.Exec(ctx, `INSERT INTO mimas.reconciled_rights (restore_id, entitlement_id, how, version)
			VALUES ($1, $2, 'admin', $3) ON CONFLICT (restore_id, entitlement_id) DO NOTHING`, current, id, version)
		if err != nil {
			return err
		}
		if already = tag.RowsAffected() == 0; already {
			return nil
		}
		return audit.Record(ctx, tx, audit.Event{Action: "reconciliation.confirmed_by_hand", TargetKind: "entitlement", TargetID: id,
			Details: map[string]any{"restore_id": current, "integration": integration, "external_id": externalID,
				"version": version, "state": state, "reason": reason}})
	})
	return already, err
}
