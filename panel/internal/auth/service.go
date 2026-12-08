package auth

import (
	"context"
	"errors"
	"fmt"
	"regexp"
	"slices"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/audit"
	panelcrypto "github.com/1mishots/mimas/panel/internal/crypto"
)

// Scopes of API tokens (ADR-0017). An administrator session holds all of them.
const (
	ScopeUsersRead         = "users:read"
	ScopeEntitlementsRead  = "entitlements:read"
	ScopeEntitlementsWrite = "entitlements:write"
)

// Scopes returns the closed list of scopes, in a stable order.
func Scopes() []string {
	return []string{ScopeUsersRead, ScopeEntitlementsRead, ScopeEntitlementsWrite}
}

var (
	ErrAlreadySetUp       = errors.New("the first administrator already exists")
	ErrInvalidSetupToken  = errors.New("setup token is invalid, used or expired")
	ErrInvalidUsername    = errors.New("username must be 1-64 characters: a-z, 0-9, '.', '_', '-', starting with a letter or digit")
	ErrInvalidCredentials = errors.New("invalid username or password")
	ErrUnauthenticated    = errors.New("authentication required")
	ErrForbidden          = errors.New("not allowed for this credential")
	ErrInvalidRequest     = errors.New("invalid request")
	ErrNotFound           = errors.New("not found")
	ErrBusy               = errors.New("too many concurrent password checks")
	// ErrCSRF: a cookie session's request without its own CSRF token (ADR-0023).
	ErrCSRF = errors.New("the request failed the CSRF check")
)

// LockedError is returned while logins for a username are locked.
type LockedError struct{ RetryAfter time.Duration }

func (e *LockedError) Error() string {
	return fmt.Sprintf("too many failed logins; retry after %s", e.RetryAfter.Round(time.Second))
}

// Policy holds the limits of ADR-0017.
type Policy struct {
	SetupTokenMaxTTL    time.Duration
	SessionTTL          time.Duration
	SessionIdle         time.Duration
	APITokenMaxTTL      time.Duration
	MaxFailures         int
	FailureWindow       time.Duration
	Lockout             time.Duration
	ThrottleRetention   time.Duration
	MaxConcurrentHashes int
	HashWait            time.Duration
	// Failed logins under unknown names are counted per window and become
	// one audit record when the window closes (ADR-0025). Windows start at
	// UnknownFailureOrigin plus whole windows; tests move the origin.
	UnknownFailureWindow time.Duration
	UnknownFailureOrigin time.Time
	// ADR-0023: a password step waits for its code SecondFactorTTL (п.11);
	// an enrollment or recovery session and a pending seed last
	// EnrollmentTTL; a confirmation of dangerous operations lasts
	// ConfirmationTTL (п.16).
	SecondFactorTTL time.Duration
	EnrollmentTTL   time.Duration
	ConfirmationTTL time.Duration
	// TOTPClock gives the time of TOTP steps; nil is the database clock, the
	// one clock of every panel process. Only tests set it, to use several
	// codes of one account without waiting for the next step.
	TOTPClock func(context.Context) (time.Time, error)
}

// DefaultPolicy returns the ADR-0017 values.
func DefaultPolicy() Policy {
	return Policy{
		SetupTokenMaxTTL:     24 * time.Hour,
		SessionTTL:           12 * time.Hour,
		SessionIdle:          30 * time.Minute,
		APITokenMaxTTL:       366 * 24 * time.Hour,
		MaxFailures:          5,
		FailureWindow:        15 * time.Minute,
		Lockout:              15 * time.Minute,
		ThrottleRetention:    24 * time.Hour,
		MaxConcurrentHashes:  4,
		HashWait:             2 * time.Second,
		UnknownFailureWindow: 15 * time.Minute,
		UnknownFailureOrigin: time.Date(2000, 1, 1, 0, 0, 0, 0, time.UTC),
		SecondFactorTTL:      5 * time.Minute,
		EnrollmentTTL:        15 * time.Minute,
		ConfirmationTTL:      5 * time.Minute,
	}
}

// Principal is an authenticated caller.
type Principal struct {
	Kind         Kind      // KindSession or KindAPI
	Role         Role      // the account's role for a session (ADR-0023); empty for an API token
	Stage        Stage     // a session's stage (ADR-0023 п.10–11); empty for an API token
	Transport    Transport // how a session travels; empty for an API token
	AdminID      string
	Username     string
	CredentialID string // session or API token id
	Name         string // API token name
	Scopes       []string
	Integration  string // the integration an API token acts for (ADR-0018); empty for a session
}

// Allows reports whether the principal may use scope.
func (p Principal) Allows(scope string) bool {
	if p.Kind == KindSession {
		return slices.Contains(Scopes(), scope)
	}
	return p.Kind == KindAPI && slices.Contains(p.Scopes, scope)
}

// Admin is an administrator account.
type Admin struct {
	ID       string
	Username string
}

// Session is a newly issued administrator session. A cookie session also
// carries its CSRF token: a separate random value, never derived from Token.
type Session struct {
	Token     string
	CSRF      string
	Role      Role
	Stage     Stage
	ExpiresAt time.Time
}

// Transport is how a session travels; a session is accepted only that way.
type Transport string

const (
	TransportBearer Transport = "bearer"
	TransportCookie Transport = "cookie"
)

// APITokenRequest describes a token to issue. A token with a rights scope
// must name the integration whose rights it reads or writes (ADR-0018).
type APITokenRequest struct {
	Name        string
	Scopes      []string
	TTL         time.Duration
	Integration string
}

// APIToken is a newly issued API token; Token is shown only once.
type APIToken struct {
	ID          string
	Token       string
	Name        string
	Scopes      []string
	Integration string
	ExpiresAt   time.Time
}

// APITokenInfo describes a token without its secret.
type APITokenInfo struct {
	ID         string
	Name       string
	Scopes     []string
	CreatedAt  time.Time
	ExpiresAt  time.Time
	RevokedAt  *time.Time
	LastUsedAt *time.Time
	// Integration whose rights the token reads or writes; nil without one.
	Integration *string
}

// Service implements ADR-0017 on PostgreSQL. All times come from the
// database clock (now()), one clock for every panel process.
type Service struct {
	pool    *pgxpool.Pool
	secrets Secrets // the TOTP seeds; nil refuses every TOTP operation
	hasher  Hasher
	policy  Policy
	keys    ThrottleKeys
	hashes  chan struct{}
	dummy   string
	// Seams for tests that count PBKDF2 computations.
	verify  func(stored, password string) (bool, error)
	newHash func(password string) (string, error)
}

// dummyPassword only feeds the timing hash for unknown usernames; it never
// opens a session (TestTheDummyPasswordNeverLogsIn).
const dummyPassword = "mimas dummy password for timing"

var (
	usernamePattern = regexp.MustCompile(`^[a-z0-9][a-z0-9._-]{0,63}$`)
	uuidPattern     = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
)

// ThrottleKeys gives the counter keys of a name under every key version
// that acts, the current one first (ADR-0028); *crypto.Ring is one. It is
// called before a login transaction opens, never inside one.
type ThrottleKeys interface {
	LoginThrottleKeys(ctx context.Context, username string) ([]panelcrypto.ThrottleKey, error)
}

var errNoThrottleKeys = errors.New("login counters have no key: this service cannot log in")

// NewService prepares the service; it computes one dummy hash so that a
// login for an unknown username costs the same as for a real one. Without
// keys (nil) the service works but refuses every login.
func NewService(pool *pgxpool.Pool, hasher Hasher, policy Policy, keys ThrottleKeys) (*Service, error) {
	if policy.MaxConcurrentHashes < 1 || policy.MaxFailures < 1 || policy.UnknownFailureWindow < time.Minute {
		return nil, errors.New("auth policy: limits must be positive")
	}
	// An old key version is retired a fixed window after the switch; any
	// counter that can still matter must be younger than that (ADR-0028).
	if policy.FailureWindow <= 0 || policy.Lockout <= 0 || policy.ThrottleRetention <= 0 ||
		policy.FailureWindow >= panelcrypto.ThrottleTransition || policy.Lockout >= panelcrypto.ThrottleTransition ||
		policy.ThrottleRetention+time.Hour > panelcrypto.ThrottleTransition {
		return nil, errors.New("auth policy: the throttle windows must fit the login-throttle key transition window")
	}
	if policy.SecondFactorTTL <= 0 || policy.EnrollmentTTL <= 0 || policy.ConfirmationTTL <= 0 ||
		policy.SecondFactorTTL > policy.SessionTTL || policy.EnrollmentTTL > policy.SessionTTL || policy.ConfirmationTTL > policy.SessionTTL {
		return nil, errors.New("auth policy: the second factor, enrollment and confirmation times must be positive and within a session")
	}
	dummy, err := hasher.Hash(dummyPassword)
	if err != nil {
		return nil, err
	}
	s := &Service{pool: pool, hasher: hasher, policy: policy, keys: keys, hashes: make(chan struct{}, policy.MaxConcurrentHashes), dummy: dummy}
	s.verify, s.newHash = hasher.Verify, hasher.Hash
	if secrets, ok := keys.(Secrets); ok {
		s.secrets = secrets
	}
	return s, nil
}

func interval(d time.Duration) string { return fmt.Sprintf("%d milliseconds", d.Milliseconds()) }

func setUpDone(ctx context.Context, q interface {
	QueryRow(context.Context, string, ...any) pgx.Row
}) (bool, error) {
	var done bool
	err := q.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM mimas.panel_setup)`).Scan(&done)
	return done, err
}

// CreateSetupToken issues a one-time token for creating the first administrator.
func (s *Service) CreateSetupToken(ctx context.Context, ttl time.Duration) (string, error) {
	if ttl <= 0 || ttl > s.policy.SetupTokenMaxTTL {
		return "", fmt.Errorf("%w: setup token lifetime must be positive and at most %s", ErrInvalidRequest, s.policy.SetupTokenMaxTTL)
	}
	done, err := setUpDone(ctx, s.pool)
	if err != nil {
		return "", err
	}
	if done {
		return "", ErrAlreadySetUp
	}
	token, err := newToken(KindSetup)
	if err != nil {
		return "", err
	}
	err = pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		if _, err := tx.Exec(ctx, `INSERT INTO mimas.setup_tokens (token_hash, expires_at) VALUES ($1, now() + $2::interval)`,
			digest(token), interval(ttl)); err != nil {
			return err
		}
		return audit.Record(ctx, tx, audit.Event{Action: "setup_token.create", Details: map[string]any{"lifetime_seconds": int64(ttl.Seconds())}})
	})
	if err != nil {
		return "", err
	}
	return token, nil
}

// CompleteSetup creates the first administrator. The setup token is spent
// and the single panel_setup row is inserted in one transaction, so of any
// number of parallel attempts exactly one succeeds.
func (s *Service) CompleteSetup(ctx context.Context, setupToken, username, password string) (Admin, error) {
	if kind, ok := kindOf(setupToken); !ok || kind != KindSetup {
		return Admin{}, ErrInvalidSetupToken
	}
	if !usernamePattern.MatchString(username) {
		return Admin{}, ErrInvalidUsername
	}
	if err := CheckPassword(password); err != nil {
		return Admin{}, err
	}
	// Cheap checks first: a wrong token never costs a PBKDF2 computation.
	done, err := setUpDone(ctx, s.pool)
	if err != nil {
		return Admin{}, err
	}
	if done {
		return Admin{}, ErrAlreadySetUp
	}
	var usable bool
	if err := s.pool.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM mimas.setup_tokens
		WHERE token_hash = $1 AND used_at IS NULL AND expires_at > now())`, digest(setupToken)).Scan(&usable); err != nil {
		return Admin{}, err
	}
	if !usable {
		return Admin{}, ErrInvalidSetupToken
	}
	hash, err := s.hash(ctx, password)
	if err != nil {
		return Admin{}, err
	}
	admin := Admin{Username: username}
	err = pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		// Lock the token row, then check and spend it with the real clock:
		// now() is the transaction start, and a condition checked before a
		// lock wait is not re-checked when the other transaction leaves the
		// row unchanged (same class as the Codex finding on PR #24).
		var tokenID string
		err := tx.QueryRow(ctx, `SELECT id FROM mimas.setup_tokens WHERE token_hash = $1 FOR UPDATE`, digest(setupToken)).Scan(&tokenID)
		if errors.Is(err, pgx.ErrNoRows) {
			return ErrInvalidSetupToken
		}
		if err != nil {
			return err
		}
		err = tx.QueryRow(ctx, `UPDATE mimas.setup_tokens SET used_at = clock_timestamp()
			WHERE id = $1 AND used_at IS NULL AND expires_at > clock_timestamp() RETURNING id`, tokenID).Scan(&tokenID)
		if errors.Is(err, pgx.ErrNoRows) {
			return ErrInvalidSetupToken
		}
		if err != nil {
			return err
		}
		if err := tx.QueryRow(ctx, `INSERT INTO mimas.admins (username, password_hash, role) VALUES ($1, $2, $3) RETURNING id`,
			username, hash, RoleAdministrator).Scan(&admin.ID); err != nil {
			return err
		}
		if _, err := tx.Exec(ctx, `INSERT INTO mimas.panel_setup (admin_id, setup_token_id) VALUES ($1, $2)`, admin.ID, tokenID); err != nil {
			return err
		}
		return audit.Record(ctx, tx, audit.Event{Action: "admin.setup", TargetKind: "admin", TargetID: admin.ID,
			Details: map[string]any{"username": username}, Actor: &audit.Actor{Kind: audit.ActorAdmin, ID: username}})
	})
	var pg *pgconn.PgError
	if errors.As(err, &pg) && pg.Code == "23505" { // unique_violation: another setup won
		return Admin{}, ErrAlreadySetUp
	}
	if err != nil {
		return Admin{}, err
	}
	return admin, nil
}

// hash and check bound the number of concurrent PBKDF2 computations.
func (s *Service) acquire(ctx context.Context) error {
	wait, cancel := context.WithTimeout(ctx, s.policy.HashWait)
	defer cancel()
	select {
	case s.hashes <- struct{}{}:
		return nil
	case <-wait.Done():
		return ErrBusy
	}
}

func (s *Service) release() { <-s.hashes }

func (s *Service) hash(ctx context.Context, password string) (string, error) {
	if err := s.acquire(ctx); err != nil {
		return "", err
	}
	defer s.release()
	return s.newHash(password)
}

// throttleKeys gives the counter keys of username (ADR-0028): HMAC-SHA-256
// under the current login-throttle key first, then the version being
// retired, if any (the unkeyed SHA-256 version 0 during the switch). The
// typed name is never stored: people type passwords into the name field.
// Keys come from the key ring before any transaction of the service opens.
func (s *Service) throttleKeys(ctx context.Context, username string) ([]panelcrypto.ThrottleKey, error) {
	if s.keys == nil {
		return nil, errNoThrottleKeys
	}
	keys, err := s.keys.LoginThrottleKeys(ctx, username)
	if err != nil {
		return nil, err
	}
	if len(keys) < 1 || len(keys) > 2 {
		return nil, errors.New("login counters: unexpected number of key versions")
	}
	return keys, nil
}

// errAccountChanged: the account's password was replaced, or the account was
// disabled, after this login checked the password (review of #43).
var errAccountChanged = errors.New("the account changed during the login")

// errStaleThrottleKeys: the key snapshot of a login is older than the
// login-throttle version the database writes now (a rotation came between).
var errStaleThrottleKeys = errors.New("login counter keys changed; read them again")

func staleKeys(err error) bool {
	var pgErr *pgconn.PgError
	return errors.Is(err, errStaleThrottleKeys) || errors.As(err, &pgErr) && pgErr.Code == "40001"
}

// holdCurrentVersion share-locks the login-throttle key row of version until
// the transaction ends, if it is still the writing one; a rotation waits for
// the lock. A login transaction takes it before any counter row, so all of
// them lock in one order (key row, then counters) and a rotation queued on
// the key row cannot close a wait cycle with them.
func holdCurrentVersion(ctx context.Context, tx pgx.Tx, version int64) error {
	var current bool
	if err := tx.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM mimas.encryption_keys
		WHERE purpose = 'login-throttle' AND version = $1 AND write_active FOR SHARE)`, version).Scan(&current); err != nil {
		return err
	}
	if !current {
		return errStaleThrottleKeys
	}
	return nil
}

// reserveAttempt counts this attempt before any password is checked, so
// parallel guesses cannot pass the limit. It returns a LockedError when the
// username is locked or this attempt exceeds the limit. Keys obtained just
// before a rotation are refused by the database (only the current version
// is written); the attempt is then counted again with the new keys.
func (s *Service) reserveAttempt(ctx context.Context, username string) error {
	for try := 1; ; try++ {
		keys, err := s.throttleKeys(ctx, username)
		if err != nil {
			return err
		}
		err = s.countAttempt(ctx, keys)
		if try < 3 && staleKeys(err) {
			continue
		}
		return err
	}
}

// countAttempt merges the counter of the version being retired into the
// current one, then counts the attempt (ADR-0028 clarification 1): every
// attempt looks at both versions, even when the current counter exists,
// so a lock or failures kept under the old key are never skipped. While a
// counter acts (its window or its lock lasts) the failures add up, the
// earlier window start and the later lock win; an expired one is dropped,
// as ADR-0017 drops it anyway. One transaction does all of it.
func (s *Service) countAttempt(ctx context.Context, keys []panelcrypto.ThrottleKey) error {
	current := keys[0]
	// Stale counters go away without waiting for rows a login holds.
	if _, err := s.pool.Exec(ctx, `DELETE FROM mimas.login_throttle WHERE (key_version, name_key) IN (
			SELECT key_version, name_key FROM mimas.login_throttle
			WHERE last_failure_at < now() - $1::interval AND (locked_until IS NULL OR locked_until < now())
			FOR UPDATE SKIP LOCKED)`, interval(s.policy.ThrottleRetention)); err != nil {
		return err
	}
	var locked *LockedError
	err := pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		if err := holdCurrentVersion(ctx, tx, current.Version); err != nil {
			return err
		}
		for _, old := range keys[1:] {
			if _, err := tx.Exec(ctx, `WITH old AS (
					DELETE FROM mimas.login_throttle WHERE key_version = $3 AND name_key = $4
					RETURNING failures, window_started_at, locked_until, last_failure_at)
				INSERT INTO mimas.login_throttle AS t (key_version, name_key, failures, window_started_at, locked_until, last_failure_at)
				SELECT $1, $2, failures, window_started_at, locked_until, last_failure_at FROM old
				WHERE locked_until > now() OR (locked_until IS NULL AND window_started_at > now() - $5::interval)
				ON CONFLICT (key_version, name_key) DO UPDATE SET
					failures = CASE WHEN t.locked_until > now() OR (t.locked_until IS NULL AND t.window_started_at > now() - $5::interval)
						THEN t.failures + EXCLUDED.failures ELSE EXCLUDED.failures END,
					window_started_at = CASE WHEN t.locked_until > now() OR (t.locked_until IS NULL AND t.window_started_at > now() - $5::interval)
						THEN least(t.window_started_at, EXCLUDED.window_started_at) ELSE EXCLUDED.window_started_at END,
					locked_until = CASE WHEN t.locked_until > now() OR (t.locked_until IS NULL AND t.window_started_at > now() - $5::interval)
						THEN greatest(t.locked_until, EXCLUDED.locked_until) ELSE EXCLUDED.locked_until END,
					last_failure_at = greatest(t.last_failure_at, EXCLUDED.last_failure_at)`,
				current.Version, current.Key, old.Version, old.Key, interval(s.policy.FailureWindow)); err != nil {
				return err
			}
		}
		var attempts int
		if err := tx.QueryRow(ctx, `INSERT INTO mimas.login_throttle AS t (key_version, name_key, failures, window_started_at, last_failure_at)
			VALUES ($1, $2, 1, now(), now())
			ON CONFLICT (key_version, name_key) DO UPDATE SET
				failures = CASE WHEN t.locked_until <= now() OR (t.locked_until IS NULL AND t.window_started_at <= now() - $3::interval) THEN 1 ELSE t.failures + 1 END,
				window_started_at = CASE WHEN t.locked_until <= now() OR (t.locked_until IS NULL AND t.window_started_at <= now() - $3::interval) THEN now() ELSE t.window_started_at END,
				locked_until = CASE WHEN t.locked_until <= now() THEN NULL ELSE t.locked_until END,
				last_failure_at = now()
			RETURNING failures`, current.Version, current.Key, interval(s.policy.FailureWindow)).Scan(&attempts); err != nil {
			return err
		}
		// Failures are not reset while a lock lasts, so a locked username
		// always lands here; the lock time is set once and never extended.
		if attempts > s.policy.MaxFailures {
			var seconds float64
			if err := tx.QueryRow(ctx, `UPDATE mimas.login_throttle
				SET locked_until = CASE WHEN locked_until > now() THEN locked_until ELSE now() + $3::interval END
				WHERE key_version = $1 AND name_key = $2 RETURNING extract(epoch FROM locked_until - now())::float8`,
				current.Version, current.Key, interval(s.policy.Lockout)).Scan(&seconds); err != nil {
				return err
			}
			locked = &LockedError{RetryAfter: time.Duration(seconds * float64(time.Second))}
		}
		return nil // the count is committed even when the attempt is refused
	})
	if err != nil {
		return err
	}
	if locked != nil {
		return locked
	}
	return nil
}

// Login checks the password and issues a session for the Authorization
// header (scripts, ADR-0023 V14). It is a restricted session (ADR-0023
// п.10–11): it waits for the TOTP code (SecondFactor) or, for an account
// without TOTP, may only enable it (StartEnrollment, ConfirmEnrollment).
func (s *Service) Login(ctx context.Context, username, password string) (Session, error) {
	return s.login(ctx, username, password, TransportBearer)
}

// LoginWeb issues a session for the browser cookie, with its CSRF token.
func (s *Service) LoginWeb(ctx context.Context, username, password string) (Session, error) {
	return s.login(ctx, username, password, TransportCookie)
}

func (s *Service) login(ctx context.Context, username, password string, transport Transport) (Session, error) {
	if !usernamePattern.MatchString(username) {
		return Session{}, ErrInvalidCredentials
	}
	if err := s.reserveAttempt(ctx, username); err != nil {
		var locked *LockedError
		if errors.As(err, &locked) {
			var known bool
			if err := s.pool.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM mimas.admins WHERE username = $1)`, username).Scan(&known); err == nil {
				s.loginFailed(ctx, username, "locked", known)
			}
		}
		return Session{}, err
	}
	var adminID, stored string
	var role Role
	err := s.pool.QueryRow(ctx, `SELECT id, password_hash, role FROM mimas.admins WHERE username = $1`,
		username).Scan(&adminID, &stored, &role)
	known := err == nil
	if errors.Is(err, pgx.ErrNoRows) {
		stored = s.dummy
	} else if err != nil {
		return Session{}, err
	}
	if err := s.acquire(ctx); err != nil {
		return Session{}, err
	}
	ok, verr := s.verify(stored, password)
	s.release()
	// A disabled account is refused like a wrong password, after the same
	// work, by the check at the session's commit below.
	if !known || verr != nil || !ok {
		s.loginFailed(ctx, username, "invalid_credentials", known)
		return Session{}, ErrInvalidCredentials
	}
	// The stage is decided at commit, below: a session waiting for the
	// code (the account has TOTP) or an enrollment session (it has none;
	// TOTP is mandatory, ADR-0023 В3-а). Both tokens are made now.
	waiting, waitingCSRF, err := newSession(transport, StageSecondFactor)
	if err != nil {
		return Session{}, err
	}
	var session Session
	// The attempt is counted once, above. Finishing is repeated alone when
	// a rotation makes the key snapshot old (review of #41). Keys are read
	// outside the transaction (never Ring inside one); the transaction holds
	// the current key row, so no rotation can commit before it.
	for try := 1; ; try++ {
		keys, err := s.throttleKeys(ctx, username)
		if err != nil {
			return Session{}, err
		}
		session = waiting
		err = pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
			if err := holdCurrentVersion(ctx, tx, keys[0].Version); err != nil {
				return err
			}
			// The account as it is at commit (review of #43): the row is
			// share-locked, so a password change, a disabling, a role change
			// or an enabled TOTP either commits first and is seen here, or
			// waits for this session and then revokes it. The password was
			// checked against stored; a different hash now means it was replaced.
			var current string
			var nowDisabled bool
			if err := tx.QueryRow(ctx, `SELECT password_hash, role, disabled_at IS NOT NULL FROM mimas.admins WHERE id = $1 FOR SHARE`,
				adminID).Scan(&current, &session.Role, &nowDisabled); err != nil {
				return err
			}
			if current != stored || nowDisabled {
				return errAccountChanged
			}
			withTOTP, err := hasTOTP(ctx, tx, adminID)
			if err != nil {
				return err
			}
			ttl := s.policy.SecondFactorTTL
			if !withTOTP {
				session.Stage, ttl = StageEnrollment, s.policy.EnrollmentTTL
				// Without TOTP the password was the whole proof: the
				// failures end here. With TOTP they end only with a right
				// code, so a known password does not reset the count of
				// guessed codes.
				if err := clearCounters(ctx, tx, keys); err != nil {
					return err
				}
			}
			return insertSession(ctx, tx, adminID, username, transport, waitingCSRF, ttl, &session, map[string]any{})
		})
		if try < 3 && staleKeys(err) {
			continue
		}
		if errors.Is(err, errAccountChanged) {
			s.loginFailed(ctx, username, "invalid_credentials", true)
			return Session{}, ErrInvalidCredentials
		}
		if err != nil {
			return Session{}, err
		}
		break
	}
	return session, nil
}

// loginFailed records a refused login (MIM-SEC-004). Under a real name it
// is a record of its own; under an unknown name only a counter of the
// current window grows, apart from the log, and the name is written neither
// there nor in the log (ADR-0025): a stream of guessed names cannot grow the
// log. The throttle keeps only keys of the name (throttleKeys). Both are
// best effort: a failure to write does not turn the refusal into an internal
// error, so it cannot help an attacker either.
func (s *Service) loginFailed(ctx context.Context, username, reason string, known bool) {
	if !known {
		invalid, locked := 1, 0
		if reason == "locked" {
			invalid, locked = 0, 1
		}
		_, _ = s.pool.Exec(ctx, `INSERT INTO mimas.login_failure_windows AS w (window_start, invalid_credentials, locked, first_at, last_at)
			VALUES (date_bin($1::interval, now(), $2), $3, $4, now(), now())
			ON CONFLICT (window_start) DO UPDATE SET invalid_credentials = w.invalid_credentials + EXCLUDED.invalid_credentials,
				locked = w.locked + EXCLUDED.locked, last_at = greatest(w.last_at, EXCLUDED.last_at)`,
			interval(s.policy.UnknownFailureWindow), s.policy.UnknownFailureOrigin, invalid, locked)
		return
	}
	_ = audit.RecordAlone(ctx, s.pool, audit.Event{Action: "login.failed", Outcome: reason,
		Details: map[string]any{"username": username}, Actor: &audit.Actor{Kind: audit.ActorAnonymous}})
}

// FlushUnknownFailures turns every window of failures under unknown names
// that closed at least grace ago into one appended audit record and removes
// its counter, in one transaction per window; it returns how many windows it
// wrote. A window is taken with SKIP LOCKED, so two panels never write it
// twice. Existing records are never changed.
func (s *Service) FlushUnknownFailures(ctx context.Context, grace time.Duration) (int, error) {
	written := 0
	for {
		done := false
		err := pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
			var start, first, last time.Time
			var invalid, locked int
			err := tx.QueryRow(ctx, `DELETE FROM mimas.login_failure_windows WHERE window_start = (
					SELECT window_start FROM mimas.login_failure_windows
					WHERE window_start + $1::interval + $2::interval <= now()
					ORDER BY window_start LIMIT 1 FOR UPDATE SKIP LOCKED)
				RETURNING window_start, invalid_credentials, locked, first_at, last_at`,
				interval(s.policy.UnknownFailureWindow), interval(grace)).Scan(&start, &invalid, &locked, &first, &last)
			if errors.Is(err, pgx.ErrNoRows) {
				done = true
				return nil
			}
			if err != nil {
				return err
			}
			return audit.Record(ctx, tx, audit.Event{Action: "login.failed.unknown", Outcome: "counted",
				Actor: &audit.Actor{Kind: audit.ActorAnonymous},
				Details: map[string]any{"window_start": start.UTC(), "window_minutes": int(s.policy.UnknownFailureWindow.Minutes()),
					"invalid_credentials": invalid, "locked": locked, "first_at": first.UTC(), "last_at": last.UTC()}})
		})
		if err != nil {
			return written, err
		}
		if done {
			return written, nil
		}
		written++
	}
}

// Authenticate resolves a token from the Authorization header. Missing,
// malformed, unknown, expired, idle and revoked credentials, sessions issued
// for the cookie and sessions of disabled accounts all give
// ErrUnauthenticated. An API token is only read here: the caller records an
// accepted request with MarkTokenUsed, so a request refused by the token's
// rate limit writes nothing (issue #82).
func (s *Service) Authenticate(ctx context.Context, token string) (Principal, error) {
	kind, ok := kindOf(token)
	if !ok {
		return Principal{}, ErrUnauthenticated
	}
	var p Principal
	var err error
	switch kind {
	case KindSession:
		p.Kind = KindSession
		err = s.pool.QueryRow(ctx, `UPDATE mimas.admin_sessions AS s SET last_seen_at = now()
			FROM mimas.admins AS a
			WHERE s.token_hash = $1 AND a.id = s.admin_id AND s.transport = 'bearer' AND a.disabled_at IS NULL
				AND s.revoked_at IS NULL AND s.expires_at > now() AND s.last_seen_at > now() - $2::interval
			RETURNING s.id, a.id, a.username, a.role, s.stage, s.transport`, digest(token), interval(s.policy.SessionIdle)).Scan(
			&p.CredentialID, &p.AdminID, &p.Username, &p.Role, &p.Stage, &p.Transport)
	case KindAPI:
		p.Kind = KindAPI
		err = s.pool.QueryRow(ctx, `SELECT t.id, a.id, a.username, t.name, t.scopes, coalesce(t.integration, '')
			FROM mimas.api_tokens AS t JOIN mimas.admins AS a ON a.id = t.created_by
			WHERE t.token_hash = $1 AND t.revoked_at IS NULL AND t.expires_at > now()`, digest(token)).Scan(
			&p.CredentialID, &p.AdminID, &p.Username, &p.Name, &p.Scopes, &p.Integration)
	default: // a setup or recovery token is never a bearer credential
		return Principal{}, ErrUnauthenticated
	}
	if errors.Is(err, pgx.ErrNoRows) {
		return Principal{}, ErrUnauthenticated
	}
	if err != nil {
		return Principal{}, err
	}
	return p, nil
}

// MarkTokenUsed records the use of an accepted request with an API token.
// The UPDATE checks revocation and expiry again and waits for a revocation
// another transaction is committing, so a token revoked after Authenticate
// is refused with ErrUnauthenticated.
func (s *Service) MarkTokenUsed(ctx context.Context, p Principal) error {
	if p.Kind != KindAPI {
		return ErrUnauthenticated
	}
	tag, err := s.pool.Exec(ctx, `UPDATE mimas.api_tokens SET last_used_at = now()
		WHERE id = $1 AND revoked_at IS NULL AND expires_at > now()`, p.CredentialID)
	if err != nil {
		return err
	}
	if tag.RowsAffected() != 1 {
		return ErrUnauthenticated
	}
	return nil
}

// AuthenticateCookie resolves a session token from the browser cookie. With
// checkCSRF (every changing request) the session's own CSRF token must come
// too. Only a session issued for the cookie is accepted here.
//
// One UPDATE decides and refreshes (review of #43): it waits for a
// revocation another transaction is committing (a logout, or the role change
// or disabling that revokes the account's sessions) and then checks the row
// again, so the request is refused; a wrong CSRF token matches no row and
// does not extend the session. Only when nothing matched, a read tells a CSRF
// failure from an invalid session.
func (s *Service) AuthenticateCookie(ctx context.Context, token, csrf string, checkCSRF bool) (Principal, error) {
	if kind, ok := kindOf(token); !ok || kind != KindSession {
		return Principal{}, ErrUnauthenticated
	}
	var csrfDigest []byte
	if checkCSRF {
		if kind, ok := csrfKind(csrf); ok && kind == KindCSRF {
			csrfDigest = digest(csrf)
		}
	}
	p := Principal{Kind: KindSession}
	err := s.pool.QueryRow(ctx, `UPDATE mimas.admin_sessions AS s SET last_seen_at = now()
		FROM mimas.admins AS a
		WHERE s.token_hash = $1 AND a.id = s.admin_id AND s.transport = 'cookie' AND a.disabled_at IS NULL
			AND s.revoked_at IS NULL AND s.expires_at > now() AND s.last_seen_at > now() - $2::interval
			AND (NOT $3 OR s.csrf_hash = $4)
		RETURNING s.id, a.id, a.username, a.role, s.stage, s.transport`,
		digest(token), interval(s.policy.SessionIdle), checkCSRF, csrfDigest).Scan(&p.CredentialID, &p.AdminID, &p.Username, &p.Role, &p.Stage, &p.Transport)
	if err == nil {
		return p, nil
	}
	if !errors.Is(err, pgx.ErrNoRows) {
		return Principal{}, err
	}
	if !checkCSRF {
		return Principal{}, ErrUnauthenticated
	}
	var valid bool
	if err := s.pool.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM mimas.admin_sessions AS s JOIN mimas.admins AS a ON a.id = s.admin_id
		WHERE s.token_hash = $1 AND s.transport = 'cookie' AND a.disabled_at IS NULL
			AND s.revoked_at IS NULL AND s.expires_at > now() AND s.last_seen_at > now() - $2::interval)`,
		digest(token), interval(s.policy.SessionIdle)).Scan(&valid); err != nil {
		return Principal{}, err
	}
	if valid {
		return Principal{}, ErrCSRF
	}
	return Principal{}, ErrUnauthenticated
}

// Logout revokes the caller's own session.
func (s *Service) Logout(ctx context.Context, p Principal) error {
	if p.Kind != KindSession {
		return ErrForbidden
	}
	return pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		tag, err := tx.Exec(ctx, `UPDATE mimas.admin_sessions SET revoked_at = now() WHERE id = $1 AND revoked_at IS NULL`, p.CredentialID)
		if err != nil || tag.RowsAffected() == 0 {
			return err
		}
		return audit.Record(ctx, tx, audit.Event{Action: "session.end", TargetKind: "session", TargetID: p.CredentialID})
	})
}

// CreateAPIToken issues a scoped token; only an administrator session may.
func (s *Service) CreateAPIToken(ctx context.Context, p Principal, req APITokenRequest) (APIToken, error) {
	name, scopes, ttl := req.Name, req.Scopes, req.TTL
	if p.Kind != KindSession {
		return APIToken{}, ErrForbidden
	}
	if n := len([]rune(name)); n < 1 || n > 100 {
		return APIToken{}, fmt.Errorf("%w: name must be 1-100 characters", ErrInvalidRequest)
	}
	if len(scopes) == 0 {
		return APIToken{}, fmt.Errorf("%w: at least one scope is required", ErrInvalidRequest)
	}
	for i, scope := range scopes {
		if !slices.Contains(Scopes(), scope) || slices.Contains(scopes[:i], scope) {
			return APIToken{}, fmt.Errorf("%w: unknown or repeated scope %q", ErrInvalidRequest, scope)
		}
	}
	if ttl <= 0 || ttl > s.policy.APITokenMaxTTL {
		return APIToken{}, fmt.Errorf("%w: lifetime must be positive and at most %s", ErrInvalidRequest, s.policy.APITokenMaxTTL)
	}
	if req.Integration != "" && !usernamePattern.MatchString(req.Integration) {
		return APIToken{}, fmt.Errorf("%w: integration must be 1-64 characters: a-z, 0-9, '.', '_', '-'", ErrInvalidRequest)
	}
	rights := slices.Contains(scopes, ScopeEntitlementsRead) || slices.Contains(scopes, ScopeEntitlementsWrite)
	if rights && req.Integration == "" {
		return APIToken{}, fmt.Errorf("%w: a token with entitlements scopes needs an integration", ErrInvalidRequest)
	}
	token, err := newToken(KindAPI)
	if err != nil {
		return APIToken{}, err
	}
	created := APIToken{Token: token, Name: name, Scopes: slices.Clone(scopes), Integration: req.Integration}
	err = pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		if err := tx.QueryRow(ctx, `INSERT INTO mimas.api_tokens (name, token_hash, scopes, created_by, expires_at, integration)
			VALUES ($1, $2, $3, $4, now() + $5::interval, nullif($6, '')) RETURNING id, expires_at`,
			name, digest(token), scopes, p.AdminID, interval(ttl), req.Integration).Scan(&created.ID, &created.ExpiresAt); err != nil {
			return err
		}
		return audit.Record(ctx, tx, audit.Event{Action: "api_token.create", TargetKind: "api_token", TargetID: created.ID,
			Details: map[string]any{"name": name, "scopes": scopes, "integration": req.Integration, "expires_at": created.ExpiresAt.UTC()}})
	})
	if err != nil {
		return APIToken{}, err
	}
	return created, nil
}

// ListAPITokens returns at most limit tokens after the token after (from the
// start when empty), in creation order (created_at, id).
func (s *Service) ListAPITokens(ctx context.Context, p Principal, after string, limit int) ([]APITokenInfo, error) {
	if p.Kind != KindSession {
		return nil, ErrForbidden
	}
	if after != "" {
		var known bool
		if uuidPattern.MatchString(after) {
			if err := s.pool.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM mimas.api_tokens WHERE id = $1)`, after).Scan(&known); err != nil {
				return nil, err
			}
		}
		if !known {
			return nil, fmt.Errorf("%w: after must be a token id", ErrInvalidPage)
		}
	}
	rows, err := s.pool.Query(ctx, `SELECT id, name, scopes, created_at, expires_at, revoked_at, last_used_at, integration
		FROM mimas.api_tokens WHERE $1 = '' OR (created_at, id) > (SELECT created_at, id FROM mimas.api_tokens WHERE id::text = $1)
		ORDER BY created_at, id LIMIT $2`, after, limit)
	if err != nil {
		return nil, err
	}
	return pgx.CollectRows(rows, func(row pgx.CollectableRow) (APITokenInfo, error) {
		var i APITokenInfo
		err := row.Scan(&i.ID, &i.Name, &i.Scopes, &i.CreatedAt, &i.ExpiresAt, &i.RevokedAt, &i.LastUsedAt, &i.Integration)
		return i, err
	})
}

// RevokeAPIToken revokes a token at once; revoking twice is not an error.
func (s *Service) RevokeAPIToken(ctx context.Context, p Principal, id string) error {
	if p.Kind != KindSession {
		return ErrForbidden
	}
	if !uuidPattern.MatchString(id) {
		return ErrNotFound
	}
	return pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		var revokedBefore bool
		err := tx.QueryRow(ctx, `SELECT revoked_at IS NOT NULL FROM mimas.api_tokens WHERE id = $1 FOR UPDATE`, id).Scan(&revokedBefore)
		if errors.Is(err, pgx.ErrNoRows) {
			return ErrNotFound
		}
		if err != nil || revokedBefore {
			return err // revoking twice is not an error and not a change
		}
		if _, err := tx.Exec(ctx, `UPDATE mimas.api_tokens SET revoked_at = now() WHERE id = $1`, id); err != nil {
			return err
		}
		return audit.Record(ctx, tx, audit.Event{Action: "api_token.revoke", TargetKind: "api_token", TargetID: id})
	})
}

// ErrInvalidPage: a token list cursor that names no token.
var ErrInvalidPage = errors.New("invalid page request")
