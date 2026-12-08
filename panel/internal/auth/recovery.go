package auth

import (
	"context"
	"errors"
	"fmt"
	"time"

	"github.com/jackc/pgx/v5"

	"github.com/1mishots/mimas/panel/internal/alerts"
	"github.com/1mishots/mimas/panel/internal/audit"
)

// ErrInvalidRecoveryToken covers a malformed, unknown, used or expired
// recovery token and one whose account was disabled meanwhile: the caller
// learns nothing about which.
var ErrInvalidRecoveryToken = errors.New("recovery token is invalid, used or expired")

// CreateRecoveryToken issues a one-time token that recovers the access of
// the account username (ADR-0026 п. 8). Only the host makes it: the command
// reads the panel's settings and database. Like a setup token it lives at
// most SetupTokenMaxTTL, and only its SHA-256 is stored. A disabled account
// gets none: disabling is an administrator's decision, not a lost password.
func (s *Service) CreateRecoveryToken(ctx context.Context, username string, ttl time.Duration) (string, error) {
	if ttl <= 0 || ttl > s.policy.SetupTokenMaxTTL {
		return "", fmt.Errorf("%w: recovery token lifetime must be positive and at most %s", ErrInvalidRequest, s.policy.SetupTokenMaxTTL)
	}
	token, err := newToken(KindRecovery)
	if err != nil {
		return "", err
	}
	err = pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		var adminID string
		err := tx.QueryRow(ctx, `SELECT id FROM mimas.admins WHERE username = $1 AND disabled_at IS NULL FOR SHARE`, username).Scan(&adminID)
		if errors.Is(err, pgx.ErrNoRows) {
			return ErrNotFound
		}
		if err != nil {
			return err
		}
		if _, err := tx.Exec(ctx, `INSERT INTO mimas.recovery_tokens (admin_id, token_hash, expires_at) VALUES ($1, $2, now() + $3::interval)`,
			adminID, digest(token), interval(ttl)); err != nil {
			return err
		}
		return audit.Record(ctx, tx, audit.Event{Action: "recovery_token.create", TargetKind: "admin", TargetID: adminID,
			Details: map[string]any{"username": username, "lifetime_seconds": int64(ttl.Seconds())}, Actor: &audit.Actor{Kind: audit.ActorHost}})
	})
	if err != nil {
		return "", err
	}
	return token, nil
}

// Recover spends a recovery token and sets the account's new password
// (ADR-0026 п. 9, В21-а): its TOTP seeds and recovery codes are deleted, so
// the next login enrolls TOTP again; every session of the account ends; the
// lockout of the name is cleared; the audit names the host as the actor; the
// recovery needs attention until an Administrator marks it as seen.
// It returns the account's username. Of any number of parallel uses of one
// token exactly one succeeds: the token is spent by a conditional UPDATE in
// the transaction of the change.
func (s *Service) Recover(ctx context.Context, recoveryToken, password string) (string, error) {
	if kind, ok := kindOf(recoveryToken); !ok || kind != KindRecovery {
		return "", ErrInvalidRecoveryToken
	}
	if err := CheckPassword(password); err != nil {
		return "", err
	}
	// Cheap check first: a wrong token never costs a PBKDF2 computation.
	var adminID, username string
	err := s.pool.QueryRow(ctx, `SELECT a.id, a.username FROM mimas.recovery_tokens t JOIN mimas.admins a ON a.id = t.admin_id
		WHERE t.token_hash = $1 AND t.used_at IS NULL AND t.expires_at > now() AND a.disabled_at IS NULL`,
		digest(recoveryToken)).Scan(&adminID, &username)
	if errors.Is(err, pgx.ErrNoRows) {
		return "", ErrInvalidRecoveryToken
	}
	if err != nil {
		return "", err
	}
	hash, err := s.hash(ctx, password)
	if err != nil {
		return "", err
	}
	err = s.withCountersCleared(ctx, username, func(tx pgx.Tx) error {
		// Lock the token row, then check and spend it with the real clock, as
		// CompleteSetup does: a condition checked before a lock wait is not
		// checked again when the other transaction leaves the row unchanged.
		var tokenID string
		err := tx.QueryRow(ctx, `SELECT id FROM mimas.recovery_tokens WHERE token_hash = $1 FOR UPDATE`, digest(recoveryToken)).Scan(&tokenID)
		if errors.Is(err, pgx.ErrNoRows) {
			return ErrInvalidRecoveryToken
		}
		if err != nil {
			return err
		}
		err = tx.QueryRow(ctx, `UPDATE mimas.recovery_tokens SET used_at = clock_timestamp()
			WHERE id = $1 AND admin_id = $2 AND used_at IS NULL AND expires_at > clock_timestamp() RETURNING id`, tokenID, adminID).Scan(&tokenID)
		if errors.Is(err, pgx.ErrNoRows) {
			return ErrInvalidRecoveryToken
		}
		if err != nil {
			return err
		}
		// The account row is locked like a disabling locks it: a disabling
		// either commits first and is seen here, or waits for this change.
		tag, err := tx.Exec(ctx, `UPDATE mimas.admins SET password_hash = $2 WHERE id = $1 AND disabled_at IS NULL`, adminID, hash)
		if err != nil {
			return err
		}
		if tag.RowsAffected() != 1 {
			return ErrInvalidRecoveryToken
		}
		for _, sql := range []string{`DELETE FROM mimas.admin_totp WHERE admin_id = $1`, `DELETE FROM mimas.admin_recovery_codes WHERE admin_id = $1`,
			`UPDATE mimas.admin_sessions SET revoked_at = now() WHERE admin_id = $1 AND revoked_at IS NULL`} {
			if _, err := tx.Exec(ctx, sql, adminID); err != nil {
				return err
			}
		}
		// The Dashboard shows it in "needs attention" until an Administrator
		// marks it as seen (ADR-0026 п. 9).
		if err := alerts.Raise(ctx, tx, alerts.Alert{Code: alerts.CodeAdminRecovered, ResourceKind: "admin", ResourceID: adminID,
			Details: map[string]string{"username": username}}); err != nil {
			return err
		}
		return audit.Record(ctx, tx, audit.Event{Action: "admin.recover", TargetKind: "admin", TargetID: adminID,
			Details: map[string]any{"username": username}, Actor: &audit.Actor{Kind: audit.ActorHost}})
	})
	if err != nil {
		return "", err
	}
	return username, nil
}
