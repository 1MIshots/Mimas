package auth

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"

	"github.com/1mishots/mimas/panel/internal/audit"
)

// Role of an administrator account (ADR-0023). An account has exactly one.
type Role string

const (
	RoleAdministrator Role = "administrator"
	RoleOperator      Role = "operator"
	RoleReadOnly      Role = "read_only"
)

// Roles returns every role, in a stable order.
func Roles() []Role { return []Role{RoleAdministrator, RoleOperator, RoleReadOnly} }

var (
	// ErrLastAdministrator: the change would leave no active administrator.
	ErrLastAdministrator = errors.New("the last active administrator cannot be disabled or given another role")
	// ErrUsernameTaken: another account already has this username.
	ErrUsernameTaken = errors.New("an account with this username already exists")
)

// AdminInfo is an account as the account list shows it; never its password.
type AdminInfo struct {
	ID         string
	Username   string
	Role       Role
	CreatedAt  time.Time
	DisabledAt *time.Time
}

// AdminChange changes an account's role and/or whether it is disabled.
type AdminChange struct {
	Role     *Role
	Disabled *bool
}

func validRole(r Role) bool { return slices.Contains(Roles(), r) }

// ListAdmins returns every account in username order. Who may call it is
// decided by the route matrix of the API (ADR-0023 п.2).
func (s *Service) ListAdmins(ctx context.Context) ([]AdminInfo, error) {
	rows, err := s.pool.Query(ctx, `SELECT id, username, role, created_at, disabled_at FROM mimas.admins ORDER BY username`)
	if err != nil {
		return nil, err
	}
	return pgx.CollectRows(rows, func(row pgx.CollectableRow) (AdminInfo, error) {
		var a AdminInfo
		err := row.Scan(&a.ID, &a.Username, &a.Role, &a.CreatedAt, &a.DisabledAt)
		return a, err
	})
}

// CreateAdmin adds an account with a role and an initial password; the
// password is never logged or audited.
func (s *Service) CreateAdmin(ctx context.Context, username, password string, role Role) (Admin, error) {
	if !usernamePattern.MatchString(username) {
		return Admin{}, ErrInvalidUsername
	}
	if !validRole(role) {
		return Admin{}, fmt.Errorf("%w: role must be administrator, operator or read_only", ErrInvalidRequest)
	}
	if err := CheckPassword(password); err != nil {
		return Admin{}, err
	}
	hash, err := s.hash(ctx, password)
	if err != nil {
		return Admin{}, err
	}
	admin := Admin{Username: username}
	err = pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		if err := tx.QueryRow(ctx, `INSERT INTO mimas.admins (username, password_hash, role) VALUES ($1, $2, $3) RETURNING id`,
			username, hash, role).Scan(&admin.ID); err != nil {
			return err
		}
		return audit.Record(ctx, tx, audit.Event{Action: "admin.create", TargetKind: "admin", TargetID: admin.ID,
			Details: map[string]any{"username": username, "role": string(role)}})
	})
	var pg *pgconn.PgError
	if errors.As(err, &pg) && pg.Code == "23505" {
		return Admin{}, ErrUsernameTaken
	}
	if err != nil {
		return Admin{}, err
	}
	return admin, nil
}

// UpdateAdmin changes an account's role or disables/enables it. Every
// active administrator row is locked first, so two parallel demotions are
// serialized and the second sees the first: the last active administrator
// is never disabled or demoted (the database checks the same). A role
// change or disabling revokes all sessions of the account at once.
func (s *Service) UpdateAdmin(ctx context.Context, id string, change AdminChange) error {
	if !uuidPattern.MatchString(id) {
		return ErrNotFound
	}
	if change.Role == nil && change.Disabled == nil {
		return fmt.Errorf("%w: nothing to change", ErrInvalidRequest)
	}
	if change.Role != nil && !validRole(*change.Role) {
		return fmt.Errorf("%w: role must be administrator, operator or read_only", ErrInvalidRequest)
	}
	return pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		rows, err := tx.Query(ctx, `SELECT id::text FROM mimas.admins WHERE role = 'administrator' AND disabled_at IS NULL
			ORDER BY id FOR UPDATE`)
		if err != nil {
			return err
		}
		activeAdmins, err := pgx.CollectRows(rows, pgx.RowTo[string])
		if err != nil {
			return err
		}
		var username string
		var role Role
		var disabled bool
		err = tx.QueryRow(ctx, `SELECT username, role, disabled_at IS NOT NULL FROM mimas.admins WHERE id = $1 FOR UPDATE`, id).
			Scan(&username, &role, &disabled)
		if errors.Is(err, pgx.ErrNoRows) {
			return ErrNotFound
		}
		if err != nil {
			return err
		}
		newRole, newDisabled := role, disabled
		if change.Role != nil {
			newRole = *change.Role
		}
		if change.Disabled != nil {
			newDisabled = *change.Disabled
		}
		stillAdmin := newRole == RoleAdministrator && !newDisabled
		if slices.Contains(activeAdmins, id) && !stillAdmin && len(activeAdmins) == 1 {
			return ErrLastAdministrator
		}
		if newRole == role && newDisabled == disabled {
			return nil
		}
		if _, err := tx.Exec(ctx, `UPDATE mimas.admins SET role = $2,
			disabled_at = CASE WHEN $3 THEN coalesce(disabled_at, now()) ELSE NULL END WHERE id = $1`, id, newRole, newDisabled); err != nil {
			return err
		}
		if _, err := tx.Exec(ctx, `UPDATE mimas.admin_sessions SET revoked_at = now() WHERE admin_id = $1 AND revoked_at IS NULL`, id); err != nil {
			return err
		}
		if newRole != role {
			if err := audit.Record(ctx, tx, audit.Event{Action: "admin.role.change", TargetKind: "admin", TargetID: id,
				Details: map[string]any{"username": username, "from": string(role), "to": string(newRole)}}); err != nil {
				return err
			}
		}
		if newDisabled != disabled {
			action := "admin.enable"
			if newDisabled {
				action = "admin.disable"
			}
			if err := audit.Record(ctx, tx, audit.Event{Action: action, TargetKind: "admin", TargetID: id,
				Details: map[string]any{"username": username}}); err != nil {
				return err
			}
		}
		return nil
	})
}

// ChangePassword changes the caller's own password after checking the
// current one; the caller's other sessions are revoked.
func (s *Service) ChangePassword(ctx context.Context, p Principal, current, next string) error {
	if p.Kind != KindSession {
		return ErrForbidden
	}
	if err := CheckPassword(next); err != nil {
		return err
	}
	var stored string
	if err := s.pool.QueryRow(ctx, `SELECT password_hash FROM mimas.admins WHERE id = $1`, p.AdminID).Scan(&stored); err != nil {
		return err
	}
	if err := s.acquire(ctx); err != nil {
		return err
	}
	ok, verr := s.verify(stored, current)
	s.release()
	if verr != nil || !ok {
		return ErrInvalidCredentials
	}
	hash, err := s.hash(ctx, next)
	if err != nil {
		return err
	}
	return pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		tag, err := tx.Exec(ctx, `UPDATE mimas.admins SET password_hash = $2 WHERE id = $1 AND password_hash = $3`, p.AdminID, hash, stored)
		if err != nil {
			return err
		}
		if tag.RowsAffected() != 1 { // changed meanwhile: the current password is no longer known to be right
			return ErrInvalidCredentials
		}
		if _, err := tx.Exec(ctx, `UPDATE mimas.admin_sessions SET revoked_at = now()
			WHERE admin_id = $1 AND id <> $2 AND revoked_at IS NULL`, p.AdminID, p.CredentialID); err != nil {
			return err
		}
		return audit.Record(ctx, tx, audit.Event{Action: "admin.password.change", TargetKind: "admin", TargetID: p.AdminID,
			Details: map[string]any{"username": p.Username}})
	})
}
