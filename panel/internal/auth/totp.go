package auth

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"time"

	"github.com/jackc/pgx/v5"

	"github.com/1mishots/mimas/panel/internal/audit"
	panelcrypto "github.com/1mishots/mimas/panel/internal/crypto"
)

// Stage of a session (ADR-0023 п.10–11). Only a full session reaches the
// API; the others may do one thing each, as the route table says.
type Stage string

const (
	StageFull         Stage = "full"
	StageSecondFactor Stage = "second_factor" // the password was right; only a code may follow
	StageEnrollment   Stage = "enrollment"    // an account without TOTP; it may only enable TOTP
	StageRecovery     Stage = "recovery"      // a recovery code was used; it may only enroll a new seed
)

// Stages returns every stage, in a stable order.
func Stages() []Stage { return []Stage{StageFull, StageSecondFactor, StageEnrollment, StageRecovery} }

var (
	// ErrInvalidCode: a TOTP or recovery code that is wrong, already used,
	// out of its time window or of another account.
	ErrInvalidCode = errors.New("the code is wrong, already used or out of time")
	// ErrTOTPEnabled: an enrollment session of an account that has TOTP now.
	ErrTOTPEnabled = errors.New("TOTP is already enabled for this account")
	// ErrNoEnrollment: no pending seed, or it expired.
	ErrNoEnrollment = errors.New("no TOTP enrollment is pending; start a new one")
	// ErrTOTPRequired: the last active administrator cannot turn TOTP off.
	ErrTOTPRequired = errors.New("the last active administrator cannot turn TOTP off; enroll a new seed instead")
	// ErrSecondFactorRequired, ErrEnrollmentRequired: a restricted session
	// on a route of a full one.
	ErrSecondFactorRequired = errors.New("this session needs the second factor first")
	ErrEnrollmentRequired   = errors.New("this session may only enable TOTP")
	errNoSecrets            = errors.New("TOTP needs the key ring: this service cannot use TOTP")
)

// StageError is the refusal of a session whose stage a route does not list:
// a restricted session is told what it must do first; a full session on a
// route of a restricted one (finishing a login) is simply not allowed.
func StageError(s Stage) error {
	switch s {
	case StageSecondFactor:
		return ErrSecondFactorRequired
	case StageEnrollment, StageRecovery:
		return ErrEnrollmentRequired
	}
	return ErrForbidden
}

// Secrets encrypts and decrypts values under the DEKs (ADR-0027); the key
// ring (*crypto.Ring) is one. Its calls open transactions of their own and
// are never made inside a transaction of this service.
type Secrets interface {
	Encrypt(ctx context.Context, where panelcrypto.Location, plain []byte) ([]byte, error)
	Decrypt(ctx context.Context, where panelcrypto.Location, value []byte) ([]byte, error)
}

func seedLocation(id string) panelcrypto.Location {
	return panelcrypto.Location{Purpose: "totp-seed", Table: "mimas.admin_totp", Column: "seed", RowID: id}
}

// Enrollment is a new seed, shown once: the key for manual entry and the
// otpauth link. Neither is ever shown again or stored unencrypted.
type Enrollment struct {
	Key       string
	URI       string
	ExpiresAt time.Time
}

// EnrollmentResult: the recovery codes, shown once, and the full session
// that replaces a restricted one (nil when a full session re-enrolled).
type EnrollmentResult struct {
	RecoveryCodes []string
	Session       *Session
}

func enrolling(s Stage) bool { return s == StageEnrollment || s == StageRecovery || s == StageFull }

// totpStep is the current TOTP step by the database clock, the one clock of
// every panel process; tests may give their own clock in the policy.
func (s *Service) totpStep(ctx context.Context) (int64, error) {
	if s.policy.TOTPClock != nil {
		t, err := s.policy.TOTPClock(ctx)
		return t.Unix() / totpPeriod, err
	}
	var unix int64
	err := s.pool.QueryRow(ctx, `SELECT floor(extract(epoch FROM clock_timestamp()))::bigint`).Scan(&unix)
	return unix / totpPeriod, err
}

// seedRef is a matched code: the seed row and the step of the code.
type seedRef struct {
	id   string
	step int64
}

// codeStep finds the step of code under the account's confirmed seed (or
// its pending one). The seed is decrypted in Go, outside any transaction of
// this service, and cleared after use; neither the seed nor the code is
// ever sent to SQL, only the step.
func (s *Service) codeStep(ctx context.Context, adminID string, pending bool, code string) (seedRef, error) {
	if s.secrets == nil {
		return seedRef{}, errNoSecrets
	}
	if !validCode(code) {
		return seedRef{}, ErrInvalidCode
	}
	var ref seedRef
	var sealed []byte
	// A pending seed's age is decided once, when it is confirmed.
	err := s.pool.QueryRow(ctx, `SELECT id::text, seed FROM mimas.admin_totp WHERE admin_id = $1 AND (confirmed_at IS NULL) = $2`,
		adminID, pending).Scan(&ref.id, &sealed)
	if errors.Is(err, pgx.ErrNoRows) {
		if pending {
			return seedRef{}, ErrNoEnrollment
		}
		return seedRef{}, ErrInvalidCode
	}
	if err != nil {
		return seedRef{}, err
	}
	seed, err := s.secrets.Decrypt(ctx, seedLocation(ref.id), sealed)
	if err != nil {
		return seedRef{}, err
	}
	defer clear(seed)
	now, err := s.totpStep(ctx)
	if err != nil {
		return seedRef{}, err
	}
	step, ok := matchStep(seed, code, now)
	if !ok {
		return seedRef{}, ErrInvalidCode
	}
	ref.step = step
	return ref, nil
}

// spendStep accepts the code once (п.7): one conditional UPDATE records its
// step only if it is later than the last accepted one, so of two parallel
// requests with one code only one passes, and a used code never passes again.
func spendStep(ctx context.Context, tx pgx.Tx, ref seedRef) error {
	tag, err := tx.Exec(ctx, `UPDATE mimas.admin_totp SET last_step = $2
		WHERE id = $1 AND confirmed_at IS NOT NULL AND last_step < $2`, ref.id, ref.step)
	if err != nil {
		return err
	}
	if tag.RowsAffected() != 1 {
		return ErrInvalidCode
	}
	return nil
}

// countCode counts a code attempt in the login counters of the name before
// the code is checked: wrong codes are the same brute-force protection as
// passwords (п.11, ADR-0017).
func (s *Service) countCode(ctx context.Context, username string) error {
	err := s.reserveAttempt(ctx, username)
	var locked *LockedError
	if errors.As(err, &locked) {
		s.loginFailed(ctx, username, "locked", true)
	}
	return err
}

// codeFailed records a refused code without the code (MIM-SEC-004); best
// effort, like loginFailed.
func (s *Service) codeFailed(ctx context.Context, p Principal, purpose string, err error) error {
	if !errors.Is(err, ErrInvalidCode) && !errors.Is(err, ErrInvalidCredentials) {
		return err
	}
	action, outcome := "totp.failed", "invalid_code"
	if purpose == "login" {
		action, outcome = "login.failed", "invalid_second_factor"
	}
	if errors.Is(err, ErrInvalidCredentials) {
		outcome = "invalid_credentials"
	}
	_ = audit.RecordAlone(ctx, s.pool, audit.Event{Action: action, Outcome: outcome, TargetKind: "admin", TargetID: p.AdminID,
		Details: map[string]any{"username": p.Username, "purpose": purpose}, Actor: &audit.Actor{Kind: audit.ActorAdmin, ID: p.Username}})
	return err
}

// withCountersCleared runs fn in one transaction that also clears the
// login counters of username: a right code ends the failures, as a right
// password did before TOTP (ADR-0017). Like the login, it is repeated when a
// key rotation makes the key snapshot old (ADR-0028).
func (s *Service) withCountersCleared(ctx context.Context, username string, fn func(pgx.Tx) error) error {
	for try := 1; ; try++ {
		keys, err := s.throttleKeys(ctx, username)
		if err != nil {
			return err
		}
		err = pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
			if err := holdCurrentVersion(ctx, tx, keys[0].Version); err != nil {
				return err
			}
			if err := fn(tx); err != nil {
				return err
			}
			return clearCounters(ctx, tx, keys)
		})
		if try < 3 && staleKeys(err) {
			continue
		}
		return err
	}
}

// clearCounters removes the counters of every acting key version, the old
// one first: the same row order as countAttempt.
func clearCounters(ctx context.Context, tx pgx.Tx, keys []panelcrypto.ThrottleKey) error {
	for i := len(keys) - 1; i >= 0; i-- {
		if _, err := tx.Exec(ctx, `DELETE FROM mimas.login_throttle WHERE key_version = $1 AND name_key = $2`, keys[i].Version, keys[i].Key); err != nil {
			return err
		}
	}
	return nil
}

// accountRole share-locks the account row (lock is "FOR SHARE" or "FOR
// UPDATE"): a disabling or a role change either commits first and is seen,
// or waits for this transaction and then revokes what it issued.
func accountRole(ctx context.Context, tx pgx.Tx, adminID, lock string) (Role, error) {
	var role Role
	var disabled bool
	err := tx.QueryRow(ctx, `SELECT role, disabled_at IS NOT NULL FROM mimas.admins WHERE id = $1 `+lock, adminID).Scan(&role, &disabled)
	if errors.Is(err, pgx.ErrNoRows) || err == nil && disabled {
		return "", ErrUnauthenticated
	}
	return role, err
}

func hasTOTP(ctx context.Context, tx pgx.Tx, adminID string) (bool, error) {
	var has bool
	err := tx.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM mimas.admin_totp WHERE admin_id = $1 AND confirmed_at IS NOT NULL)`, adminID).Scan(&has)
	return has, err
}

// spendSession ends a restricted session as it is upgraded: of two parallel
// upgrades of one session only one passes.
func spendSession(ctx context.Context, tx pgx.Tx, p Principal) error {
	tag, err := tx.Exec(ctx, `UPDATE mimas.admin_sessions SET revoked_at = now()
		WHERE id = $1 AND stage = $2 AND revoked_at IS NULL AND expires_at > now()`, p.CredentialID, p.Stage)
	if err != nil {
		return err
	}
	if tag.RowsAffected() != 1 {
		return ErrUnauthenticated
	}
	return nil
}

// newSession makes the tokens of a session issued the same way as the one
// it follows; a cookie session gets its own CSRF token.
func newSession(transport Transport, stage Stage) (Session, []byte, error) {
	token, err := newToken(KindSession)
	if err != nil {
		return Session{}, nil, err
	}
	session := Session{Token: token, Stage: stage}
	var csrfHash []byte
	if transport == TransportCookie {
		if session.CSRF, err = newToken(KindCSRF); err != nil {
			return Session{}, nil, err
		}
		csrfHash = digest(session.CSRF)
	}
	return session, csrfHash, nil
}

func insertSession(ctx context.Context, tx pgx.Tx, adminID, username string, transport Transport, csrfHash []byte, ttl time.Duration,
	session *Session, details map[string]any) error {
	var sessionID string
	if err := tx.QueryRow(ctx, `INSERT INTO mimas.admin_sessions (admin_id, token_hash, expires_at, transport, csrf_hash, stage)
		VALUES ($1, $2, now() + $3::interval, $4, $5, $6) RETURNING id, expires_at`, adminID, digest(session.Token), interval(ttl),
		transport, csrfHash, session.Stage).Scan(&sessionID, &session.ExpiresAt); err != nil {
		return err
	}
	details["transport"], details["stage"] = string(transport), string(session.Stage)
	return audit.Record(ctx, tx, audit.Event{Action: "session.create", TargetKind: "session", TargetID: sessionID,
		Details: details, Actor: &audit.Actor{Kind: audit.ActorAdmin, ID: username}})
}

// SecondFactor finishes a two-step login (п.11): with the session of the
// right password and a TOTP code it issues a full session; with a recovery
// code (one-time, п.9) a recovery session that may only enroll a new seed.
// The restricted session ends; the new one travels the same way. A wrong
// code counts like a wrong password and changes nothing else.
func (s *Service) SecondFactor(ctx context.Context, p Principal, code, recoveryCode string) (Session, error) {
	if p.Kind != KindSession || p.Stage != StageSecondFactor {
		return Session{}, ErrForbidden
	}
	if (code == "") == (recoveryCode == "") {
		return Session{}, fmt.Errorf("%w: give either code or recovery_code", ErrInvalidRequest)
	}
	if err := s.countCode(ctx, p.Username); err != nil {
		return Session{}, err
	}
	var ref seedRef
	var recovery []byte
	if code != "" {
		var err error
		if ref, err = s.codeStep(ctx, p.AdminID, false, code); err != nil {
			return Session{}, s.codeFailed(ctx, p, "login", err)
		}
	} else {
		var ok bool
		if recovery, ok = recoveryDigest(recoveryCode); !ok {
			return Session{}, s.codeFailed(ctx, p, "login", ErrInvalidCode)
		}
	}
	stage, ttl, factor := StageFull, s.policy.SessionTTL, "totp"
	if recovery != nil {
		stage, ttl, factor = StageRecovery, s.policy.EnrollmentTTL, "recovery_code"
	}
	session, csrfHash, err := newSession(p.Transport, stage)
	if err != nil {
		return Session{}, err
	}
	err = s.withCountersCleared(ctx, p.Username, func(tx pgx.Tx) error {
		var err error
		if session.Role, err = accountRole(ctx, tx, p.AdminID, "FOR SHARE"); err != nil {
			return err
		}
		if err := spendSession(ctx, tx, p); err != nil {
			return err
		}
		if recovery != nil {
			var codeID string
			err := tx.QueryRow(ctx, `UPDATE mimas.admin_recovery_codes SET used_at = now()
				WHERE admin_id = $1 AND code_hash = $2 AND used_at IS NULL RETURNING id::text`, p.AdminID, recovery).Scan(&codeID)
			if errors.Is(err, pgx.ErrNoRows) {
				return ErrInvalidCode
			}
			if err != nil {
				return err
			}
			if err := audit.Record(ctx, tx, audit.Event{Action: "totp.recovery_code.use", TargetKind: "admin", TargetID: p.AdminID,
				Details: map[string]any{"username": p.Username, "code_id": codeID}, Actor: &audit.Actor{Kind: audit.ActorAdmin, ID: p.Username}}); err != nil {
				return err
			}
		} else if err := spendStep(ctx, tx, ref); err != nil {
			return err
		}
		return insertSession(ctx, tx, p.AdminID, p.Username, p.Transport, csrfHash, ttl, &session, map[string]any{"second_factor": factor})
	})
	if err != nil {
		return Session{}, s.codeFailed(ctx, p, "login", err)
	}
	return session, nil
}

// StartEnrollment creates a new seed and shows it once (п.8). A pending
// seed replaces an earlier pending one; the confirmed seed acts until the
// new one is confirmed. An enrollment session may enroll only while the
// account has no TOTP; a full session needs a confirmation (route table).
func (s *Service) StartEnrollment(ctx context.Context, p Principal) (Enrollment, error) {
	if p.Kind != KindSession || !enrolling(p.Stage) {
		return Enrollment{}, ErrForbidden
	}
	if s.secrets == nil {
		return Enrollment{}, errNoSecrets
	}
	// The row id exists before encryption: it is in the AAD (ADR-0027).
	id, err := panelcrypto.NewID()
	if err != nil {
		return Enrollment{}, err
	}
	seed := newSeed()
	defer clear(seed)
	sealed, err := s.secrets.Encrypt(ctx, seedLocation(id), seed)
	if err != nil {
		return Enrollment{}, err
	}
	var e Enrollment
	err = pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		if _, err := accountRole(ctx, tx, p.AdminID, "FOR SHARE"); err != nil {
			return err
		}
		if p.Stage == StageEnrollment {
			has, err := hasTOTP(ctx, tx, p.AdminID)
			if err != nil {
				return err
			}
			if has {
				return ErrTOTPEnabled
			}
		}
		if _, err := tx.Exec(ctx, `DELETE FROM mimas.admin_totp WHERE admin_id = $1 AND confirmed_at IS NULL`, p.AdminID); err != nil {
			return err
		}
		if err := tx.QueryRow(ctx, `INSERT INTO mimas.admin_totp (id, admin_id, seed) VALUES ($1, $2, $3)
			RETURNING created_at + $4::interval`, id, p.AdminID, sealed, interval(s.policy.EnrollmentTTL)).Scan(&e.ExpiresAt); err != nil {
			return err
		}
		return audit.Record(ctx, tx, audit.Event{Action: "totp.enrollment.start", TargetKind: "admin", TargetID: p.AdminID,
			Details: map[string]any{"username": p.Username, "stage": string(p.Stage)}, Actor: &audit.Actor{Kind: audit.ActorAdmin, ID: p.Username}})
	})
	if err != nil {
		return Enrollment{}, err
	}
	e.Key = seedKey(seed)
	e.URI = otpauthURI(p.Username, e.Key)
	return e, nil
}

// ConfirmEnrollment enables the pending seed with its first right code
// (п.8): it replaces the confirmed seed if there is one, issues a new set of
// recovery codes (shown once; only their digests are stored) and revokes
// every other session of the account. A restricted session becomes a full
// one (a new token); a full session stays. An enrollment session cannot
// replace a seed: only a recovery code or a full, confirmed session can.
func (s *Service) ConfirmEnrollment(ctx context.Context, p Principal, code string) (EnrollmentResult, error) {
	if p.Kind != KindSession || !enrolling(p.Stage) {
		return EnrollmentResult{}, ErrForbidden
	}
	if err := s.countCode(ctx, p.Username); err != nil {
		return EnrollmentResult{}, err
	}
	ref, err := s.codeStep(ctx, p.AdminID, true, code)
	if err != nil {
		return EnrollmentResult{}, s.codeFailed(ctx, p, "enrollment", err)
	}
	codes, digests, err := newRecoveryCodes()
	if err != nil {
		return EnrollmentResult{}, err
	}
	result := EnrollmentResult{RecoveryCodes: codes}
	var next Session
	var csrfHash []byte
	if p.Stage != StageFull {
		if next, csrfHash, err = newSession(p.Transport, StageFull); err != nil {
			return EnrollmentResult{}, err
		}
	}
	err = s.withCountersCleared(ctx, p.Username, func(tx pgx.Tx) error {
		role, err := accountRole(ctx, tx, p.AdminID, "FOR UPDATE")
		if err != nil {
			return err
		}
		replaced, err := hasTOTP(ctx, tx, p.AdminID)
		if err != nil {
			return err
		}
		if replaced && p.Stage == StageEnrollment {
			return ErrTOTPEnabled
		}
		if p.Stage != StageFull {
			if err := spendSession(ctx, tx, p); err != nil {
				return err
			}
		} else {
			var live bool
			if err := tx.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM mimas.admin_sessions
				WHERE id = $1 AND stage = 'full' AND revoked_at IS NULL AND expires_at > now())`, p.CredentialID).Scan(&live); err != nil {
				return err
			}
			if !live {
				return ErrUnauthenticated
			}
		}
		if _, err := tx.Exec(ctx, `DELETE FROM mimas.admin_totp WHERE admin_id = $1 AND confirmed_at IS NOT NULL`, p.AdminID); err != nil {
			return err
		}
		tag, err := tx.Exec(ctx, `UPDATE mimas.admin_totp SET confirmed_at = now(), last_step = $3
			WHERE id = $1 AND admin_id = $2 AND confirmed_at IS NULL AND created_at > now() - $4::interval`,
			ref.id, p.AdminID, ref.step, interval(s.policy.EnrollmentTTL))
		if err != nil {
			return err
		}
		if tag.RowsAffected() != 1 {
			return ErrNoEnrollment
		}
		if err := replaceRecoveryCodes(ctx, tx, p.AdminID, digests); err != nil {
			return err
		}
		if _, err := tx.Exec(ctx, `UPDATE mimas.admin_sessions SET revoked_at = now()
			WHERE admin_id = $1 AND id <> $2 AND revoked_at IS NULL`, p.AdminID, p.CredentialID); err != nil {
			return err
		}
		if err := audit.Record(ctx, tx, audit.Event{Action: "totp.enable", TargetKind: "admin", TargetID: p.AdminID,
			Details: map[string]any{"username": p.Username, "replaced": replaced, "stage": string(p.Stage), "recovery_codes": len(digests)},
			Actor:   &audit.Actor{Kind: audit.ActorAdmin, ID: p.Username}}); err != nil {
			return err
		}
		if p.Stage == StageFull {
			return nil
		}
		next.Role = role
		return insertSession(ctx, tx, p.AdminID, p.Username, p.Transport, csrfHash, s.policy.SessionTTL, &next, map[string]any{"second_factor": "enrollment"})
	})
	if err != nil {
		return EnrollmentResult{}, s.codeFailed(ctx, p, "enrollment", err)
	}
	if p.Stage != StageFull {
		result.Session = &next
	}
	return result, nil
}

func replaceRecoveryCodes(ctx context.Context, tx pgx.Tx, adminID string, digests [][]byte) error {
	if _, err := tx.Exec(ctx, `DELETE FROM mimas.admin_recovery_codes WHERE admin_id = $1`, adminID); err != nil {
		return err
	}
	_, err := tx.Exec(ctx, `INSERT INTO mimas.admin_recovery_codes (admin_id, code_hash) SELECT $1, unnest($2::bytea[])`, adminID, digests)
	return err
}

// RegenerateRecoveryCodes issues a new set of recovery codes; the old set
// stops working (п.9). The route needs a confirmation.
func (s *Service) RegenerateRecoveryCodes(ctx context.Context, p Principal) ([]string, error) {
	if p.Kind != KindSession || p.Stage != StageFull {
		return nil, ErrForbidden
	}
	codes, digests, err := newRecoveryCodes()
	if err != nil {
		return nil, err
	}
	err = pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		if _, err := accountRole(ctx, tx, p.AdminID, "FOR UPDATE"); err != nil {
			return err
		}
		if has, err := hasTOTP(ctx, tx, p.AdminID); err != nil || !has {
			return errors.Join(err, ErrForbidden)
		}
		if err := replaceRecoveryCodes(ctx, tx, p.AdminID, digests); err != nil {
			return err
		}
		return audit.Record(ctx, tx, audit.Event{Action: "totp.recovery_codes.replace", TargetKind: "admin", TargetID: p.AdminID,
			Details: map[string]any{"username": p.Username, "recovery_codes": len(digests)}, Actor: &audit.Actor{Kind: audit.ActorAdmin, ID: p.Username}})
	})
	if err != nil {
		return nil, err
	}
	return codes, nil
}

// TOTPStatus tells whether the caller's TOTP is on and how many recovery
// codes are left; never the seed.
func (s *Service) TOTPStatus(ctx context.Context, p Principal) (enabled bool, recoveryCodes int, err error) {
	err = s.pool.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM mimas.admin_totp WHERE admin_id = $1 AND confirmed_at IS NOT NULL),
		(SELECT count(*) FROM mimas.admin_recovery_codes WHERE admin_id = $1 AND used_at IS NULL)`, p.AdminID).Scan(&enabled, &recoveryCodes)
	return enabled, recoveryCodes, err
}

// Confirm checks a fresh TOTP code and confirms dangerous operations for
// this session only, for the confirmation time (п.16, В15-а). The code is
// spent: it cannot also log in or confirm another session.
func (s *Service) Confirm(ctx context.Context, p Principal, code string) (time.Time, error) {
	if p.Kind != KindSession || p.Stage != StageFull {
		return time.Time{}, ErrForbidden
	}
	if err := s.countCode(ctx, p.Username); err != nil {
		return time.Time{}, err
	}
	ref, err := s.codeStep(ctx, p.AdminID, false, code)
	if err != nil {
		return time.Time{}, s.codeFailed(ctx, p, "confirmation", err)
	}
	var until time.Time
	err = s.withCountersCleared(ctx, p.Username, func(tx pgx.Tx) error {
		if _, err := accountRole(ctx, tx, p.AdminID, "FOR SHARE"); err != nil {
			return err
		}
		if err := spendStep(ctx, tx, ref); err != nil {
			return err
		}
		err := tx.QueryRow(ctx, `UPDATE mimas.admin_sessions SET confirmed_until = now() + $2::interval
			WHERE id = $1 AND stage = 'full' AND revoked_at IS NULL AND expires_at > now() RETURNING confirmed_until`,
			p.CredentialID, interval(s.policy.ConfirmationTTL)).Scan(&until)
		if errors.Is(err, pgx.ErrNoRows) {
			return ErrUnauthenticated
		}
		if err != nil {
			return err
		}
		return audit.Record(ctx, tx, audit.Event{Action: "session.confirm", TargetKind: "session", TargetID: p.CredentialID,
			Details: map[string]any{"username": p.Username, "until": until.UTC()}, Actor: &audit.Actor{Kind: audit.ActorAdmin, ID: p.Username}})
	})
	if err != nil {
		return time.Time{}, s.codeFailed(ctx, p, "confirmation", err)
	}
	return until, nil
}

// Confirmed tells whether this session holds a confirmation now (the
// confirmer of the API's dangerous routes). Another session of the same
// account, an API token and a restricted session never do.
func (s *Service) Confirmed(ctx context.Context, p Principal) (bool, error) {
	if p.Kind != KindSession || p.Stage != StageFull {
		return false, nil
	}
	var ok bool
	err := s.pool.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM mimas.admin_sessions
		WHERE id = $1 AND stage = 'full' AND revoked_at IS NULL AND expires_at > now() AND confirmed_until > now())`, p.CredentialID).Scan(&ok)
	return ok, err
}

// DisableTOTP turns the caller's TOTP off with the password and a current
// code (п.12): the seed and recovery codes are deleted and every session of
// the account ends; the next login enrolls again, because TOTP is mandatory
// (В3-а). The last active administrator cannot do it; it can only enroll a
// new seed.
func (s *Service) DisableTOTP(ctx context.Context, p Principal, password, code string) error {
	if p.Kind != KindSession || p.Stage != StageFull {
		return ErrForbidden
	}
	if err := s.countCode(ctx, p.Username); err != nil {
		return err
	}
	var stored string
	if err := s.pool.QueryRow(ctx, `SELECT password_hash FROM mimas.admins WHERE id = $1`, p.AdminID).Scan(&stored); err != nil {
		return err
	}
	if err := s.acquire(ctx); err != nil {
		return err
	}
	ok, verr := s.verify(stored, password)
	s.release()
	if verr != nil || !ok {
		return s.codeFailed(ctx, p, "disable", ErrInvalidCredentials)
	}
	ref, err := s.codeStep(ctx, p.AdminID, false, code)
	if err != nil {
		return s.codeFailed(ctx, p, "disable", err)
	}
	err = s.withCountersCleared(ctx, p.Username, func(tx pgx.Tx) error {
		// The same lock as a change of accounts: every active administrator
		// row, in one order, so the last one is decided once.
		rows, err := tx.Query(ctx, `SELECT id::text FROM mimas.admins WHERE role = 'administrator' AND disabled_at IS NULL ORDER BY id FOR UPDATE`)
		if err != nil {
			return err
		}
		active, err := pgx.CollectRows(rows, pgx.RowTo[string])
		if err != nil {
			return err
		}
		var current string
		var disabled bool
		if err := tx.QueryRow(ctx, `SELECT password_hash, disabled_at IS NOT NULL FROM mimas.admins WHERE id = $1 FOR UPDATE`, p.AdminID).
			Scan(&current, &disabled); err != nil {
			return err
		}
		if disabled {
			return ErrUnauthenticated
		}
		if current != stored {
			return ErrInvalidCredentials
		}
		if slices.Contains(active, p.AdminID) && len(active) == 1 {
			return ErrTOTPRequired
		}
		if err := spendStep(ctx, tx, ref); err != nil {
			return err
		}
		for _, sql := range []string{`DELETE FROM mimas.admin_totp WHERE admin_id = $1`, `DELETE FROM mimas.admin_recovery_codes WHERE admin_id = $1`,
			`UPDATE mimas.admin_sessions SET revoked_at = now() WHERE admin_id = $1 AND revoked_at IS NULL`} {
			if _, err := tx.Exec(ctx, sql, p.AdminID); err != nil {
				return err
			}
		}
		return audit.Record(ctx, tx, audit.Event{Action: "totp.disable", TargetKind: "admin", TargetID: p.AdminID,
			Details: map[string]any{"username": p.Username}, Actor: &audit.Actor{Kind: audit.ActorAdmin, ID: p.Username}})
	})
	return s.codeFailed(ctx, p, "disable", err)
}
