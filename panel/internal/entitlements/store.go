// Package entitlements stores rights written by an external panel
// (ADR-0011, ADR-0018). A right changes only by an event with a version
// greater than the current one; an event is recorded by (integration,
// event_id) before it is applied, so a repeated or stale event never
// widens access (MIM-API-001).
package entitlements

import (
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"regexp"
	"strconv"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/accessstate"
	"github.com/1mishots/mimas/panel/internal/audit"
)

// States of a right as written by the integration.
const (
	StateActive    = "active"
	StateSuspended = "suspended"
	StateRevoked   = "revoked"
	// EffectiveExpired is an active right whose validity date has passed.
	EffectiveExpired = "expired"
	maxListLimit     = 500
)

var (
	ErrInvalid     = errors.New("invalid entitlement event")
	ErrEventReused = errors.New("event_id was already used for a different request")
	ErrNotFound    = errors.New("entitlement not found")
	// ErrCursorReset: the cursor belongs to another restore of the panel,
	// or to none (the old integer form); read again from the start
	// (ADR-0024 п. 5).
	ErrCursorReset = errors.New("the cursor belongs to another restore of the panel: read the rights again from the start")
)

// Outcome of one event. It is decided when the event is first processed,
// stored with it and never changed; a replay returns it unchanged.
type Outcome string

const (
	// OutcomeApplied: the event's version was newer and the right took it.
	OutcomeApplied Outcome = "applied"
	// OutcomeStale: the right already had this or a newer version; nothing changed.
	OutcomeStale Outcome = "stale"
	// OutcomeUserMismatch: the event named another user; nothing changed.
	OutcomeUserMismatch Outcome = "user_mismatch"
)

var (
	namePattern = regexp.MustCompile(`^[a-z0-9][a-z0-9._-]{0,63}$`)
	keyPattern  = regexp.MustCompile(`^[A-Za-z0-9._:-]{1,128}$`)
)

// Event is one change from an integration.
type Event struct {
	Integration string
	ExternalID  string
	EventID     string
	Version     int64
	UserHandle  string
	State       string
	ValidUntil  *time.Time
	QuotaBytes  *int64
}

// Entitlement is the stored right.
type Entitlement struct {
	ID          string
	Integration string
	ExternalID  string
	UserHandle  string
	Version     int64
	State       string
	Effective   string
	ValidUntil  *time.Time
	QuotaBytes  *int64
	ChangeSeq   int64
	UpdatedAt   time.Time
}

// EventResult is the stored outcome of one event.
type EventResult struct {
	EventID string
	Version int64
	Outcome Outcome
	Replay  bool // the event_id was processed before; Outcome is the stored one
}

// Result answers one event with two separate things (ADR-0018): Event, the
// outcome stored for this event when it was first processed, and Current,
// the right as it is now. After later events Current may differ from what
// this event wrote; Event never does.
type Result struct {
	Event   EventResult
	Current Entitlement
}

// Store applies events in PostgreSQL.
type Store struct {
	pool *pgxpool.Pool
	// pause, set only by tests, runs inside the transaction at a stage:
	// "before-order-lock" (the row is written, the change order lock is not
	// taken yet) and "written" (everything is written, commit follows).
	pause func(ev Event, stage string)
}

// New returns a store on pool.
func New(pool *pgxpool.Pool) *Store { return &Store{pool: pool} }

func (e *Event) normalize() error {
	switch {
	case !namePattern.MatchString(e.Integration):
		return fmt.Errorf("%w: integration", ErrInvalid)
	case !keyPattern.MatchString(e.ExternalID):
		return fmt.Errorf("%w: external_id must be 1-128 characters: A-Z, a-z, 0-9, '.', '_', ':', '-'", ErrInvalid)
	case !keyPattern.MatchString(e.EventID):
		return fmt.Errorf("%w: event_id must be 1-128 characters: A-Z, a-z, 0-9, '.', '_', ':', '-'", ErrInvalid)
	case e.Version < 1:
		return fmt.Errorf("%w: version must be a positive integer", ErrInvalid)
	case !namePattern.MatchString(e.UserHandle):
		return fmt.Errorf("%w: user_handle must be 1-64 characters: a-z, 0-9, '.', '_', '-'", ErrInvalid)
	case e.State != StateActive && e.State != StateSuspended && e.State != StateRevoked:
		return fmt.Errorf("%w: state must be active, suspended or revoked", ErrInvalid)
	case e.QuotaBytes != nil && *e.QuotaBytes < 0:
		return fmt.Errorf("%w: quota_bytes must not be negative", ErrInvalid)
	}
	if e.ValidUntil != nil {
		// PostgreSQL keeps microseconds; the request digest uses the stored value.
		v := e.ValidUntil.UTC().Truncate(time.Microsecond)
		e.ValidUntil = &v
	}
	return nil
}

// digest identifies the request behind an event_id.
func (e Event) digest() []byte {
	until, quota := "-", "-"
	if e.ValidUntil != nil {
		until = e.ValidUntil.Format(time.RFC3339Nano)
	}
	if e.QuotaBytes != nil {
		quota = strconv.FormatInt(*e.QuotaBytes, 10)
	}
	sum := sha256.Sum256([]byte(e.ExternalID + "\x00" + strconv.FormatInt(e.Version, 10) + "\x00" + e.UserHandle +
		"\x00" + e.State + "\x00" + until + "\x00" + quota))
	return sum[:]
}

const selectEntitlement = `SELECT e.id, e.integration, e.external_id, u.handle, e.version, e.state,
	CASE WHEN e.state = 'active' AND e.valid_until IS NOT NULL AND e.valid_until <= now() THEN 'expired' ELSE e.state END,
	e.valid_until, e.quota_bytes, e.change_seq, e.updated_at
	FROM mimas.entitlements e JOIN mimas.users u ON u.id = e.user_id`

func scan(row pgx.Row) (Entitlement, error) {
	var e Entitlement
	err := row.Scan(&e.ID, &e.Integration, &e.ExternalID, &e.UserHandle, &e.Version, &e.State, &e.Effective,
		&e.ValidUntil, &e.QuotaBytes, &e.ChangeSeq, &e.UpdatedAt)
	if errors.Is(err, pgx.ErrNoRows) {
		return Entitlement{}, ErrNotFound
	}
	return e, err
}

type queryer interface {
	QueryRow(context.Context, string, ...any) pgx.Row
}

func get(ctx context.Context, q queryer, integration, externalID string) (Entitlement, error) {
	return scan(q.QueryRow(ctx, selectEntitlement+` WHERE e.integration = $1 AND e.external_id = $2`, integration, externalID))
}

// Get returns the right of integration with externalID.
func (s *Store) Get(ctx context.Context, integration, externalID string) (Entitlement, error) {
	return get(ctx, s.pool, integration, externalID)
}

// List returns rights of integration changed after the cursor, in change
// order, and the cursor for the next call.
func (s *Store) List(ctx context.Context, integration string, after int64, limit int) ([]Entitlement, int64, error) {
	if limit < 1 || limit > maxListLimit {
		return nil, after, fmt.Errorf("%w: limit must be 1-%d", ErrInvalid, maxListLimit)
	}
	rows, err := s.pool.Query(ctx, selectEntitlement+` WHERE e.integration = $1 AND e.change_seq > $2
		ORDER BY e.change_seq LIMIT $3`, integration, after, limit)
	if err != nil {
		return nil, after, err
	}
	list, err := pgx.CollectRows(rows, func(row pgx.CollectableRow) (Entitlement, error) { return scan(row) })
	if err != nil {
		return nil, after, err
	}
	if len(list) > 0 {
		after = list[len(list)-1].ChangeSeq
	}
	return list, after, nil
}

// Apply records and applies one event in a single transaction. A stale
// event or one for another user is not an error: it is an outcome, stored
// and answered like any other.
func (s *Store) Apply(ctx context.Context, ev Event) (Result, error) {
	if err := ev.normalize(); err != nil {
		return Result{}, err
	}
	var result Result
	err := pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		var err error
		result, err = s.apply(ctx, tx, ev)
		return err
	})
	if err != nil {
		return Result{}, err
	}
	return result, nil
}

// Lock order, the same in every transaction, so none waits for another in
// a cycle: the event row, the user row, the right row, and last the change
// order lock of the integration, which is held until commit.
func (s *Store) apply(ctx context.Context, tx pgx.Tx, ev Event) (Result, error) {
	digest := ev.digest()
	// 1. Record the event. A parallel insert of the same key waits for the
	// other transaction and then sees its row.
	tag, err := tx.Exec(ctx, `INSERT INTO mimas.entitlement_events (integration, event_id, external_id, version, request_sha256)
		VALUES ($1, $2, $3, $4, $5) ON CONFLICT (integration, event_id) DO NOTHING`,
		ev.Integration, ev.EventID, ev.ExternalID, ev.Version, digest)
	if err != nil {
		return Result{}, err
	}
	if tag.RowsAffected() == 0 {
		return replay(ctx, tx, ev, digest)
	}
	// 2. The user of a new right; an existing user is reused.
	if _, err := tx.Exec(ctx, `INSERT INTO mimas.users (handle) VALUES ($1) ON CONFLICT (handle) DO NOTHING`, ev.UserHandle); err != nil {
		return Result{}, err
	}
	var userID string
	if err := tx.QueryRow(ctx, `SELECT id FROM mimas.users WHERE handle = $1`, ev.UserHandle).Scan(&userID); err != nil {
		return Result{}, err
	}
	// 3. Lock the right, creating it if this is its first event.
	var id, currentUser string
	var current int64
	lock := `SELECT id, user_id, version FROM mimas.entitlements WHERE integration = $1 AND external_id = $2 FOR UPDATE`
	err = tx.QueryRow(ctx, lock, ev.Integration, ev.ExternalID).Scan(&id, &currentUser, &current)
	verdict, created := OutcomeApplied, false
	switch {
	case errors.Is(err, pgx.ErrNoRows):
		err = tx.QueryRow(ctx, `INSERT INTO mimas.entitlements (user_id, source, integration, external_id, version, state, valid_until, quota_bytes)
			VALUES ($1, 'external', $2, $3, $4, $5, $6, $7) ON CONFLICT (integration, external_id) DO NOTHING RETURNING id`,
			userID, ev.Integration, ev.ExternalID, ev.Version, ev.State, ev.ValidUntil, ev.QuotaBytes).Scan(&id)
		if errors.Is(err, pgx.ErrNoRows) { // created by a parallel first event
			err = tx.QueryRow(ctx, lock, ev.Integration, ev.ExternalID).Scan(&id, &currentUser, &current)
			if err != nil {
				return Result{}, err
			}
			verdict = decide(ev, userID, currentUser, current)
		} else if err != nil {
			return Result{}, err
		} else {
			created = true
		}
	case err != nil:
		return Result{}, err
	default:
		verdict = decide(ev, userID, currentUser, current)
	}
	// 4. Apply only a newer version. The change number is taken under the
	// integration's change order lock, held until commit, so numbers of one
	// integration become visible in increasing order and a reconciliation
	// cursor never passes a change that commits later.
	if verdict == OutcomeApplied {
		if s.pause != nil {
			s.pause(ev, "before-order-lock")
		}
		if _, err := tx.Exec(ctx, `SELECT pg_advisory_xact_lock(hashtextextended('mimas.entitlement_changes:' || $1, 0))`,
			ev.Integration); err != nil {
			return Result{}, err
		}
		var err error
		if created { // the new row already holds the event; only its number is renewed under the lock
			_, err = tx.Exec(ctx, `UPDATE mimas.entitlements SET change_seq = nextval('mimas.entitlement_change_seq') WHERE id = $1`, id)
		} else {
			_, err = tx.Exec(ctx, `UPDATE mimas.entitlements SET version = $2, state = $3, valid_until = $4, quota_bytes = $5,
				updated_at = now(), change_seq = nextval('mimas.entitlement_change_seq') WHERE id = $1`,
				id, ev.Version, ev.State, ev.ValidUntil, ev.QuotaBytes)
		}
		if err != nil {
			return Result{}, err
		}
		// ADR-0020: the Access State of every engine instance follows the
		// right in the same transaction.
		if err := accessstate.Changed(ctx, tx, id); err != nil {
			return Result{}, err
		}
		// ADR-0024 п. 7а: an event applied in recovery mode reconciles the
		// right in this restore.
		if err := markApplied(ctx, tx, id, ev.Version); err != nil {
			return Result{}, err
		}
	}
	if _, err := tx.Exec(ctx, `UPDATE mimas.entitlement_events SET outcome = $3, entitlement_id = $4,
		applied_seq = CASE WHEN $3 = 'applied' THEN (SELECT change_seq FROM mimas.entitlements WHERE id = $4) END
		WHERE integration = $1 AND event_id = $2`, ev.Integration, ev.EventID, string(verdict), id); err != nil {
		return Result{}, err
	}
	if s.pause != nil {
		s.pause(ev, "written")
	}
	// MIM-SEC-004: the event and its outcome (a replay of the same event
	// returned above and is not a new change). Last in the transaction: the
	// audit order lock is held from here to commit.
	if err := audit.Record(ctx, tx, audit.Event{Action: "entitlement.event", TargetKind: "entitlement", TargetID: id,
		Outcome: string(verdict), Details: map[string]any{"integration": ev.Integration, "external_id": ev.ExternalID,
			"event_id": ev.EventID, "version": ev.Version, "state": ev.State}}); err != nil {
		return Result{}, err
	}
	e, err := get(ctx, tx, ev.Integration, ev.ExternalID)
	return Result{Event: EventResult{EventID: ev.EventID, Version: ev.Version, Outcome: verdict}, Current: e}, err
}

// decide compares an event with the locked right.
func decide(ev Event, userID, currentUser string, current int64) Outcome {
	if userID != currentUser {
		return OutcomeUserMismatch
	}
	if ev.Version <= current {
		return OutcomeStale
	}
	return OutcomeApplied
}

// replay answers a repeated event_id: the outcome stored for it, unchanged,
// and the right as it is now.
func replay(ctx context.Context, tx pgx.Tx, ev Event, digest []byte) (Result, error) {
	var stored []byte
	var verdict *string
	if err := tx.QueryRow(ctx, `SELECT request_sha256, outcome FROM mimas.entitlement_events
		WHERE integration = $1 AND event_id = $2`, ev.Integration, ev.EventID).Scan(&stored, &verdict); err != nil {
		return Result{}, err
	}
	if string(stored) != string(digest) {
		return Result{}, ErrEventReused
	}
	if verdict == nil {
		return Result{}, errors.New("event recorded without an outcome")
	}
	e, err := get(ctx, tx, ev.Integration, ev.ExternalID)
	if err != nil {
		return Result{}, err
	}
	return Result{Event: EventResult{EventID: ev.EventID, Version: ev.Version, Outcome: Outcome(*verdict), Replay: true}, Current: e}, nil
}

var (
	restoredCursor = regexp.MustCompile(`^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}):([0-9]{1,19})$`)
	integerCursor  = regexp.MustCompile(`^[0-9]+$`)
)

// Changes is List for the bot, with an opaque cursor "<restore_id>:<change_seq>"
// (ADR-0024 п. 5). An empty cursor reads from the start. A cursor of
// another restore of the panel, or of the old integer form, is refused with
// ErrCursorReset: a restore brings back change numbers lower than those the
// bot has read, and the cursor would skip the changes made after it.
// restore_id changes only by restore, with the panel stopped, so it is read
// apart from the list.
func (s *Store) Changes(ctx context.Context, integration, cursor string, limit int) ([]Entitlement, string, error) {
	var current string
	if err := s.pool.QueryRow(ctx, `SELECT restore_id::text FROM mimas.installation`).Scan(&current); err != nil {
		return nil, cursor, err
	}
	var after int64
	if cursor != "" {
		m := restoredCursor.FindStringSubmatch(cursor)
		switch {
		case m == nil && integerCursor.MatchString(cursor):
			return nil, cursor, ErrCursorReset
		case m == nil:
			return nil, cursor, fmt.Errorf("%w: after must be a next_after of this list", ErrInvalid)
		case m[1] != current:
			return nil, cursor, ErrCursorReset
		}
		var err error
		if after, err = strconv.ParseInt(m[2], 10, 64); err != nil {
			return nil, cursor, fmt.Errorf("%w: after must be a next_after of this list", ErrInvalid)
		}
	}
	list, next, err := s.List(ctx, integration, after, limit)
	if err != nil {
		return nil, cursor, err
	}
	return list, current + ":" + strconv.FormatInt(next, 10), nil
}
