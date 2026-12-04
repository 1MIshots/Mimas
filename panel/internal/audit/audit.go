// Package audit is the panel's audit log (MIM-SEC-004, A1 step 9 part 2):
// every administrative change and security event, recorded in the
// transaction of the change, without secrets, readable in pages by an
// administrator. The table only grows (triggers refuse UPDATE, DELETE and
// TRUNCATE).
//
// Recorded: setup, logins (failed ones too), sessions, API tokens, rights
// events with their outcome, nodes, enrollment, certificate revocation, a
// node at another control epoch, commands and their final results. Not
// recorded (frequent machine events): heartbeats, usage deliveries, leases,
// Access State pulls and confirmations, command delivery.
package audit

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"regexp"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

// Actor kinds.
const (
	ActorAdmin     = "admin"
	ActorAPIToken  = "api_token"
	ActorNode      = "node"
	ActorSystem    = "system"
	ActorAnonymous = "anonymous"
	// ActorHost is whoever holds the host, its files and database: the
	// recovery of an administrator's access (ADR-0026 п. 9).
	ActorHost = "host"
)

var (
	ErrInvalid    = errors.New("invalid audit event")
	actionPattern = regexp.MustCompile(`^[a-z_]+(\.[a-z_]+)+$`)
	// secretKeys never appear in details, whatever the caller passes: the
	// values of these are secrets or carry them.
	secretKeys = []string{"password", "token", "secret", "csr", "private", "payload", "hash", "key"}
)

// NamesASecret reports whether a detail key names a secret under the same
// rule as Record: other stores that keep short public details (alerts)
// refuse such keys too.
func NamesASecret(key string) bool {
	lower := strings.ToLower(key)
	for _, s := range secretKeys {
		if strings.Contains(lower, s) {
			return true
		}
	}
	return false
}

// Actor is who made a change.
type Actor struct {
	Kind string `json:"kind"`
	ID   string `json:"id,omitempty"`
}

type actorKey struct{}

// WithActor returns ctx carrying the actor of the changes made with it.
func WithActor(ctx context.Context, a Actor) context.Context {
	return context.WithValue(ctx, actorKey{}, a)
}

// ActorFrom returns the actor of ctx, the system when none was set.
func ActorFrom(ctx context.Context) Actor {
	if a, ok := ctx.Value(actorKey{}).(Actor); ok && a.Kind != "" {
		return a
	}
	return Actor{Kind: ActorSystem}
}

// Event is one audit record.
type Event struct {
	Action     string
	TargetKind string
	TargetID   string
	Outcome    string
	Details    map[string]any
	// Actor, when set, replaces the actor of the context (a node enrolling
	// with a token has no identity in the context yet).
	Actor *Actor
}

// Beginner opens a transaction (a pool).
type Beginner interface {
	Begin(ctx context.Context) (pgx.Tx, error)
}

// orderLock: records take their id and commit in one order, so a reader
// paging by id never passes a record that commits later (the lesson of the
// rights cursor, ADR-0018). Taken right before the insert, held to commit.
const orderLock = "mimas.audit_order"

// Record writes e in the transaction tx of the change it records, as its
// last step: the order lock is held until tx commits. It refuses details
// that name a secret, so that a careless caller cannot put one into the
// log. It takes only a transaction: through a pool the lock would end with
// its own statement, before the insert commits (Codex review of the chain
// #28-#33); an event without a change of its own goes through RecordAlone.
func Record(ctx context.Context, tx pgx.Tx, e Event) error {
	if !actionPattern.MatchString(e.Action) || len(e.Action) > 64 {
		return fmt.Errorf("%w: action %q", ErrInvalid, e.Action)
	}
	for k := range e.Details {
		lower := strings.ToLower(k)
		for _, s := range secretKeys {
			if strings.Contains(lower, s) {
				return fmt.Errorf("%w: detail %q may carry a secret", ErrInvalid, k)
			}
		}
	}
	details := e.Details
	if details == nil {
		details = map[string]any{}
	}
	data, err := json.Marshal(details)
	if err != nil {
		return fmt.Errorf("%w: details: %v", ErrInvalid, err)
	}
	actor := ActorFrom(ctx)
	if e.Actor != nil {
		actor = *e.Actor
	}
	if _, err := tx.Exec(ctx, `SELECT pg_advisory_xact_lock(hashtextextended($1, 0))`, orderLock); err != nil {
		return err
	}
	_, err = tx.Exec(ctx, `INSERT INTO mimas.audit_events (actor_kind, actor_id, action, target_kind, target_id, outcome, details)
		VALUES ($1, nullif($2, ''), $3, nullif($4, ''), nullif($5, ''), nullif($6, ''), $7)`,
		actor.Kind, actor.ID, e.Action, e.TargetKind, e.TargetID, e.Outcome, string(data))
	return err
}

// RecordAlone writes an event that comes with no other change (a refused
// login) in a transaction of its own, so that the order lock is held until
// the record commits and a reader paging by id never passes it.
func RecordAlone(ctx context.Context, db Beginner, e Event) error {
	return pgx.BeginFunc(ctx, db, func(tx pgx.Tx) error { return Record(ctx, tx, e) })
}

// Entry is a stored record.
type Entry struct {
	ID         int64           `json:"id"`
	OccurredAt time.Time       `json:"occurred_at"`
	Actor      Actor           `json:"actor"`
	Action     string          `json:"action"`
	TargetKind string          `json:"target_kind,omitempty"`
	TargetID   string          `json:"target_id,omitempty"`
	Outcome    string          `json:"outcome,omitempty"`
	Details    json.RawMessage `json:"details"`
}

// Filter narrows a listing; empty fields match everything.
type Filter struct {
	Action   string
	TargetID string
}

type Store struct{ pool *pgxpool.Pool }

func New(pool *pgxpool.Pool) *Store { return &Store{pool: pool} }

// List returns at most limit records after id after, in id order.
func (s *Store) List(ctx context.Context, f Filter, after int64, limit int) ([]Entry, error) {
	if !validPage(f, after, limit) {
		return nil, fmt.Errorf("%w: page or filter", ErrInvalid)
	}
	return listEntries(ctx, s.pool, f, after, math.MaxInt64, limit)
}

func validPage(f Filter, after int64, limit int) bool {
	return after >= 0 && limit >= 1 && (f.Action == "" || actionPattern.MatchString(f.Action)) && len(f.TargetID) <= 128
}

type auditReader interface {
	Query(context.Context, string, ...any) (pgx.Rows, error)
}

func listEntries(ctx context.Context, db auditReader, f Filter, after, through int64, limit int) ([]Entry, error) {
	rows, err := db.Query(ctx, `SELECT id, occurred_at, actor_kind, coalesce(actor_id, ''), action, coalesce(target_kind, ''),
		coalesce(target_id, ''), coalesce(outcome, ''), details::text FROM mimas.audit_events
		WHERE id > $1 AND ($2 = '' OR action = $2) AND ($3 = '' OR target_id = $3) AND id <= $5 ORDER BY id LIMIT $4`,
		after, f.Action, f.TargetID, limit, through)
	if err != nil {
		return nil, err
	}
	return pgx.CollectRows(rows, func(row pgx.CollectableRow) (Entry, error) {
		var e Entry
		var details string
		err := row.Scan(&e.ID, &e.OccurredAt, &e.Actor.Kind, &e.Actor.ID, &e.Action, &e.TargetKind, &e.TargetID, &e.Outcome, &details)
		e.Details = json.RawMessage(details)
		e.OccurredAt = e.OccurredAt.UTC()
		return e, err
	})
}

// Purge removes the records older than retentionDays (ADR-0025: at least 90
// days; the database function keeps that floor too) a batch at a time, until
// a batch removes less than batch records. Only the owner's function
// mimas.audit_purge removes records; each batch leaves its own record of what
// it removed. It returns the number of removed records.
func Purge(ctx context.Context, pool *pgxpool.Pool, retentionDays, batch int) (int64, error) {
	if retentionDays < 90 || batch < 1 || batch > 10000 {
		return 0, fmt.Errorf("%w: retention of at least 90 days and a batch of 1-10000", ErrInvalid)
	}
	var total int64
	for {
		var removed int64
		if err := pool.QueryRow(ctx, `SELECT mimas.audit_purge(now() - make_interval(days => $1), $2)`,
			retentionDays, batch).Scan(&removed); err != nil {
			return total, err
		}
		total += removed
		if removed < int64(batch) {
			return total, nil
		}
	}
}
