// Package commands is the persistent per-node command queue (ADR-0007,
// MIM-NODE-002/004). Sequence numbers per node have no gaps; a command is
// redelivered with the same id, sequence, payload bytes, checksum and
// deadline until a final acknowledgement; delivered never means applied;
// a kind the node did not declare is never sent.
package commands

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"slices"
	"time"
	"unicode/utf8"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/audit"
	"github.com/1mishots/mimas/panel/internal/recovery"
)

// Command kinds: a closed list, there is no shell command. Step 6 adds the
// Access State kinds.
const KindPing = "ping"

// Kinds returns the closed list of command kinds.
func Kinds() []string { return []string{KindPing} }

// States of a command. Applied, failed and expired are final with a known
// outcome. needs_check is finished for delivery (never sent again) but its
// outcome is unknown: it keeps its place in the queue until the node
// reconciles it or an administrator resolves it (ADR-0021 Н1, Н2).
const (
	StateQueued     = "queued"
	StateDelivered  = "delivered"
	StateApplied    = "applied"
	StateFailed     = "failed"
	StateNeedsCheck = "needs_check" // delivered, no result by the deadline, or the node could not tell: reconcile, never re-run blindly
	StateExpired    = "expired"     // the deadline passed before delivery: the node never received it and never runs it
)

// BasisJournal: the node's durable command journal holds the final result
// of the command. The only basis a node may reconcile with in A1; a new
// one (an engine state check of a new command kind) needs an ADR.
const BasisJournal = "journal"

// Who resolved a needs_check command.
const (
	ResolvedByNode  = "node"
	ResolvedByAdmin = "admin"
)

const (
	// Window bounds the commands delivered and not yet finished (A0-02: 8,
	// an experiment parameter, not a release budget).
	Window         = 8
	maxPayload     = 16 << 10
	maxDeadline    = 24 * time.Hour
	maxKinds       = 32
	maxKindLength  = 64
	maxReasonChars = 500
	maxBasisChars  = 200
)

var (
	ErrInvalid      = errors.New("invalid command")
	ErrNotFound     = errors.New("command or node not found")
	ErrUnsupported  = errors.New("the node did not declare this command kind")
	ErrForbidden    = errors.New("the command belongs to another node")
	ErrNotDelivered = errors.New("the command has not been delivered")
	ErrConflict     = errors.New("the acknowledgement contradicts the command's state")
	// ErrNotAdmin: only an administrator resolves a command by hand.
	ErrNotAdmin = errors.New("only an administrator resolves a command by hand")
	// ErrBacklog: the node's queue holds as many unfinished commands, or as
	// many payload bytes, as allowed; nothing is queued until some finish.
	ErrBacklog = errors.New("the node's command queue is full")
)

// The queue of one node is bounded (Codex upstream review 2026-11-30): the
// delivery window bounds what is in flight, these bound what waits. A
// release value needs the load run (R10, §2.1); variables only for tests.
var (
	MaxBacklog            = 256     // unfinished commands per node
	MaxBacklogBytes int64 = 1 << 20 // their payload bytes per node
)

var uuidPattern = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)

// Command is a queued command.
type Command struct {
	ID            string
	NodeID        string
	Seq           int64
	Kind          string
	Payload       json.RawMessage
	Checksum      string // hex SHA-256 of Payload
	CreatedAt     time.Time
	Deadline      time.Time
	State         string
	DeliveredAt   *time.Time
	DeliveryCount int
	FinishedAt    *time.Time
	Reason        string
	BlockedReason string
	// Resolution of a needs_check command, nil until it is reconciled.
	Resolution *Resolved
	// RestoreID names the restore that left this command for a check
	// (ADR-0024 п. 3); empty for every other command.
	RestoreID string
}

// Resolved is how a needs_check command got its outcome: confirmed by the
// node from a state it can verify, or closed by an administrator.
type Resolved struct {
	At     time.Time
	ByKind string // ResolvedByNode or ResolvedByAdmin
	By     string // the node id, or the administrator as the audit names them (the username)
	Basis  string
	Reason string
}

// Blocked tells why delivery stopped at a command.
type Blocked struct {
	Seq    int64
	Reason string
}

// Ack is a node's final result for a command.
type Ack struct {
	CommandID string
	Seq       int64
	State     string
	Reason    string
}

// Store keeps the queue in PostgreSQL.
type Store struct {
	pool *pgxpool.Pool
	// pause, only for tests, runs inside a transaction at a named stage
	// (delivered, expired) so that a test can hold its row locks.
	pause func(ctx context.Context, tx pgx.Tx, stage string)
}

// New returns a store.
func New(pool *pgxpool.Pool) *Store { return &Store{pool: pool} }

func interval(d time.Duration) string { return fmt.Sprintf("%d milliseconds", d.Milliseconds()) }

const columns = `id, node_id, seq, kind, payload, encode(checksum, 'hex'), created_at, deadline, state,
	delivered_at, delivery_count, finished_at, coalesce(reason, ''), coalesce(blocked_reason, ''),
	resolved_at, coalesce(resolved_by_kind, ''), coalesce(resolved_by, ''), coalesce(resolution_basis, ''),
	coalesce(resolution_reason, ''), coalesce(restore_id::text, '')`

func scan(row pgx.Row) (Command, error) {
	var c Command
	var payload string
	var r Resolved
	var resolvedAt *time.Time
	err := row.Scan(&c.ID, &c.NodeID, &c.Seq, &c.Kind, &payload, &c.Checksum, &c.CreatedAt, &c.Deadline, &c.State,
		&c.DeliveredAt, &c.DeliveryCount, &c.FinishedAt, &c.Reason, &c.BlockedReason,
		&resolvedAt, &r.ByKind, &r.By, &r.Basis, &r.Reason, &c.RestoreID)
	c.Payload = json.RawMessage(payload)
	if resolvedAt != nil {
		r.At = *resolvedAt
		c.Resolution = &r
	}
	return c, err
}

func (s *Store) stage(ctx context.Context, tx pgx.Tx, name string) {
	if s.pause != nil {
		s.pause(ctx, tx, name)
	}
}

// SetKinds records the kinds a node declared in its hello. Kinds outside
// the closed list are ignored: an older panel does not know them.
func (s *Store) SetKinds(ctx context.Context, nodeID string, declared []string) error {
	return s.SetKindsAs(ctx, nil, nodeID, declared)
}

// Guard is a check run first inside a queue transaction on a node's behalf
// (nodes.Store.Guard: the node's certificate is still current); nil checks
// nothing.
type Guard = func(ctx context.Context, tx pgx.Tx) error

func check(ctx context.Context, tx pgx.Tx, guard Guard) error {
	if guard == nil {
		return nil
	}
	return guard(ctx, tx)
}

// SetKindsAs is SetKinds with guard run first in the same transaction.
func (s *Store) SetKindsAs(ctx context.Context, guard Guard, nodeID string, declared []string) error {
	if len(declared) > maxKinds {
		return fmt.Errorf("%w: at most %d command kinds", ErrInvalid, maxKinds)
	}
	known := []string{}
	for _, kind := range declared {
		if kind == "" || len(kind) > maxKindLength {
			return fmt.Errorf("%w: command kinds must be 1-%d bytes", ErrInvalid, maxKindLength)
		}
		if slices.Contains(Kinds(), kind) && !slices.Contains(known, kind) {
			known = append(known, kind)
		}
	}
	return pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		if err := check(ctx, tx, guard); err != nil {
			return err
		}
		tag, err := tx.Exec(ctx, `UPDATE mimas.nodes SET command_kinds = $2 WHERE id = $1`, nodeID, known)
		if err != nil {
			return err
		}
		if tag.RowsAffected() == 0 {
			return ErrNotFound
		}
		return nil
	})
}

// Enqueue adds a command for a node that declared its kind. A refused
// command takes no sequence number.
func (s *Store) Enqueue(ctx context.Context, nodeID, kind string, payload json.RawMessage, ttl time.Duration) (Command, error) {
	if !slices.Contains(Kinds(), kind) {
		return Command{}, fmt.Errorf("%w: unknown command kind %q", ErrInvalid, kind)
	}
	canonical, err := Canonical(payload)
	if err != nil {
		return Command{}, err
	}
	if len(canonical) > maxPayload {
		return Command{}, fmt.Errorf("%w: payload must be at most %d bytes", ErrInvalid, maxPayload)
	}
	if ttl <= 0 || ttl > maxDeadline {
		return Command{}, fmt.Errorf("%w: deadline must be in the future and at most %s ahead", ErrInvalid, maxDeadline)
	}
	if !uuidPattern.MatchString(nodeID) {
		return Command{}, ErrNotFound
	}
	sum := sha256.Sum256(canonical)
	var c Command
	err = pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		// ADR-0024 п. 3: no new command enters a queue in recovery mode.
		if err := recovery.Refuse(ctx, tx); err != nil {
			return err
		}
		// The node row lock serializes numbering and the backlog check per node.
		if err := recovery.RefusePending(ctx, tx, nodeID); err != nil {
			return err
		}
		var kinds []string
		err := tx.QueryRow(ctx, `SELECT command_kinds FROM mimas.nodes WHERE id = $1 FOR UPDATE`, nodeID).Scan(&kinds)
		if errors.Is(err, pgx.ErrNoRows) {
			return ErrNotFound
		}
		if err != nil {
			return err
		}
		if !slices.Contains(kinds, kind) {
			return ErrUnsupported
		}
		var count int
		var bytes int64
		// A needs_check command keeps its place until it is reconciled
		// (ADR-0021 У2, У4): its outcome is unknown.
		if err := tx.QueryRow(ctx, `SELECT count(*), coalesce(sum(octet_length(payload)), 0) FROM mimas.commands
			WHERE node_id = $1 AND (finished_at IS NULL OR state = 'needs_check')`, nodeID).Scan(&count, &bytes); err != nil {
			return err
		}
		if count >= MaxBacklog || bytes+int64(len(canonical)) > MaxBacklogBytes {
			return fmt.Errorf("%w: %d commands, %d payload bytes unfinished or waiting for a check", ErrBacklog, count, bytes)
		}
		// The number comes from the node's counter, never from the stored
		// history: removing old commands does not reuse numbers.
		var seq int64
		if err := tx.QueryRow(ctx, `UPDATE mimas.nodes SET command_seq = command_seq + 1 WHERE id = $1 RETURNING command_seq`,
			nodeID).Scan(&seq); err != nil {
			return err
		}
		c, err = scan(tx.QueryRow(ctx, `INSERT INTO mimas.commands (node_id, seq, kind, payload, checksum, deadline)
			VALUES ($1, $2, $3, $4, $5, now() + $6::interval) RETURNING `+columns, nodeID, seq, kind, string(canonical), sum[:], interval(ttl)))
		if err != nil {
			return err
		}
		// The checksum names the payload; the payload itself is not logged.
		return audit.Record(ctx, tx, audit.Event{Action: "command.enqueue", TargetKind: "command", TargetID: c.ID,
			Details: map[string]any{"node_id": nodeID, "kind": kind, "seq": c.Seq, "checksum": c.Checksum, "deadline": c.Deadline.UTC()}})
	})
	return c, err
}

// Poll delivers the node's unfinished commands in sequence order, at most
// Window of them, the already delivered ones again. Delivery stops before a
// command whose kind the node no longer declares; that command is marked as
// blocked with a visible reason, and nothing after it is sent.
func (s *Store) Poll(ctx context.Context, nodeID string) ([]Command, *Blocked, error) {
	return s.PollExcept(ctx, nodeID, nil)
}

// PollExcept is Poll for a stream: commands already sent on the same
// connection (except) are neither marked again nor returned, while the
// window still counts every unfinished command.
func (s *Store) PollExcept(ctx context.Context, nodeID string, except []string) ([]Command, *Blocked, error) {
	d, err := s.Deliver(ctx, nil, nodeID, except)
	return d.Commands, d.Blocked, err
}

// Delivery is the result of one delivery.
type Delivery struct {
	Commands []Command // sent now, in sequence order
	Blocked  *Blocked  // the command delivery stopped at, if any
	// Epoch is the panel's control epoch, read in the same transaction
	// (ADR-0014); every command line carries it.
	Epoch int64
	// Open lists the unfinished commands of the window up to a blocked one,
	// sent now or before: a stream keeps only these of what it has sent.
	Open []string
	// Floor: every command of the node numbered below it is finished on the
	// panel (applied, failed, expired, needs_check) or removed, and is never
	// sent again. It only grows. A node may raise its high-water mark to
	// Floor-1 at the same control epoch: a number the panel expired before
	// delivery no longer stops the mark (ADR-0021 Н2).
	Floor int64
	// NeedsCheck lists the node's commands waiting for a check, read after
	// Floor: a command below Floor not listed has a final outcome.
	NeedsCheck []Pending
}

// Pending names a command waiting for a check.
type Pending struct {
	ID  string
	Seq int64
}

// Deliver is PollExcept with guard run first in the same transaction.
func (s *Store) Deliver(ctx context.Context, guard Guard, nodeID string, except []string) (Delivery, error) {
	var d Delivery
	err := pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		d = Delivery{}
		if err := check(ctx, tx, guard); err != nil {
			return err
		}
		// ADR-0024 п. 3: no command is delivered in recovery mode.
		if err := recovery.Refuse(ctx, tx); err != nil {
			return err
		}
		if err := recovery.RefusePending(ctx, tx, nodeID); err != nil {
			return err
		}
		if err := tx.QueryRow(ctx, `SELECT epoch FROM mimas.control_epoch`).Scan(&d.Epoch); err != nil {
			return err
		}
		var kinds []string
		if err := tx.QueryRow(ctx, `SELECT command_kinds FROM mimas.nodes WHERE id = $1`, nodeID).Scan(&kinds); err != nil {
			if errors.Is(err, pgx.ErrNoRows) {
				return ErrNotFound
			}
			return err
		}
		// FOR UPDATE: an ACK that finishes a command while this waits for
		// its row makes PostgreSQL re-check finished_at and drop the row
		// (Codex review of PR #25: without the lock the update below hit the
		// commands_finished check).
		rows, err := tx.Query(ctx, `SELECT `+columns+` FROM mimas.commands WHERE node_id = $1 AND finished_at IS NULL
			ORDER BY seq LIMIT $2 FOR UPDATE`, nodeID, Window)
		if err != nil {
			return err
		}
		pending, err := pgx.CollectRows(rows, func(row pgx.CollectableRow) (Command, error) { return scan(row) })
		if err != nil {
			return err
		}
		// Expiry and delivery are decided under the same row locks (ADR-0021
		// Н2). The deadline is checked only now that the rows are locked, by
		// the current time: it may have passed while this waited for them
		// (Codex review 2026-12-01), and a check before the wait, with any
		// clock, would miss that. An overdue command is never sent: one never
		// delivered becomes expired, one delivered before needs_check.
		locked := make([]string, 0, len(pending))
		for _, c := range pending {
			locked = append(locked, c.ID)
		}
		overdue, err := expire(ctx, tx, &nodeID, locked)
		if err != nil {
			return err
		}
		pending = slices.DeleteFunc(pending, func(c Command) bool { return slices.Contains(overdue, c.ID) })
		var ids []string
		for _, c := range pending {
			if !slices.Contains(kinds, c.Kind) {
				d.Blocked = &Blocked{Seq: c.Seq, Reason: fmt.Sprintf("the node does not declare the command kind %q", c.Kind)}
				if _, err := tx.Exec(ctx, `UPDATE mimas.commands SET blocked_reason = $2 WHERE id = $1`, c.ID, d.Blocked.Reason); err != nil {
					return err
				}
				break
			}
			d.Open = append(d.Open, c.ID)
			if !slices.Contains(except, c.ID) {
				ids = append(ids, c.ID)
			}
		}
		if len(ids) > 0 {
			rows, err = tx.Query(ctx, `UPDATE mimas.commands SET state = 'delivered', delivered_at = coalesce(delivered_at, clock_timestamp()),
				delivery_count = delivery_count + 1, blocked_reason = NULL WHERE id = ANY($1) RETURNING `+columns, ids)
			if err != nil {
				return err
			}
			d.Commands, err = pgx.CollectRows(rows, func(row pgx.CollectableRow) (Command, error) { return scan(row) })
			if err != nil {
				return err
			}
			slices.SortFunc(d.Commands, func(a, b Command) int { return int(a.Seq - b.Seq) })
			s.stage(ctx, tx, "delivered")
		}
		// The floor first, then the list: a command below the floor is
		// finished, and a finished command never becomes needs_check again.
		if err := tx.QueryRow(ctx, `SELECT coalesce(
			(SELECT min(seq) FROM mimas.commands WHERE node_id = $1 AND finished_at IS NULL),
			(SELECT command_seq + 1 FROM mimas.nodes WHERE id = $1))`, nodeID).Scan(&d.Floor); err != nil {
			return err
		}
		rows, err = tx.Query(ctx, `SELECT id, seq FROM mimas.commands WHERE node_id = $1 AND state = 'needs_check' ORDER BY seq`, nodeID)
		if err != nil {
			return err
		}
		d.NeedsCheck, err = pgx.CollectRows(rows, func(row pgx.CollectableRow) (Pending, error) {
			var p Pending
			return p, row.Scan(&p.ID, &p.Seq)
		})
		return err
	})
	if err != nil {
		return Delivery{}, err
	}
	return d, nil
}

// Ack records a node's final result. Repeating the same result is harmless;
// a different result for a finished command, a result for a command never
// delivered or for another node's command is refused and changes nothing.
func (s *Store) Ack(ctx context.Context, nodeID string, ack Ack) error {
	return s.AckAs(ctx, nil, nodeID, ack)
}

// AckAs is Ack with guard run first in the same transaction.
func (s *Store) AckAs(ctx context.Context, guard Guard, nodeID string, ack Ack) error {
	if ack.State != StateApplied && ack.State != StateFailed && ack.State != StateNeedsCheck {
		return fmt.Errorf("%w: state must be applied, failed or needs_check", ErrInvalid)
	}
	if len([]rune(ack.Reason)) > maxReasonChars {
		return fmt.Errorf("%w: reason must be at most %d characters", ErrInvalid, maxReasonChars)
	}
	if !uuidPattern.MatchString(ack.CommandID) {
		return ErrNotFound
	}
	return pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		if err := check(ctx, tx, guard); err != nil {
			return err
		}
		var owner, state string
		var seq int64
		err := tx.QueryRow(ctx, `SELECT node_id, seq, state FROM mimas.commands WHERE id = $1 FOR UPDATE`, ack.CommandID).Scan(&owner, &seq, &state)
		if errors.Is(err, pgx.ErrNoRows) {
			return ErrNotFound
		}
		if err != nil {
			return err
		}
		switch {
		case owner != nodeID:
			return ErrForbidden
		case seq != ack.Seq:
			return fmt.Errorf("%w: the command has seq %d", ErrConflict, seq)
		case state == StateQueued:
			return ErrNotDelivered
		case state == ack.State:
			return nil // the same final result again
		case state != StateDelivered:
			// A late result after the deadline (needs_check) is not taken as
			// is: the node reconciles it from its journal (Н1).
			return fmt.Errorf("%w: the command already finished as %s", ErrConflict, state)
		}
		if _, err = tx.Exec(ctx, `UPDATE mimas.commands SET state = $2, finished_at = now(), reason = nullif($3, '') WHERE id = $1`,
			ack.CommandID, ack.State, ack.Reason); err != nil {
			return err
		}
		return audit.Record(ctx, tx, audit.Event{Action: "command.finish", TargetKind: "command", TargetID: ack.CommandID,
			Outcome: ack.State, Details: map[string]any{"node_id": nodeID, "seq": seq, "reason": ack.Reason}})
	})
}

// List returns at most limit commands of a node after sequence number
// after, in sequence order: a page, never the whole history.
func (s *Store) List(ctx context.Context, nodeID string, after int64, limit int) ([]Command, error) {
	if !uuidPattern.MatchString(nodeID) {
		return nil, ErrNotFound
	}
	if after < 0 || limit < 1 {
		return nil, fmt.Errorf("%w: after must not be negative and limit positive", ErrInvalid)
	}
	rows, err := s.pool.Query(ctx, `SELECT `+columns+` FROM mimas.commands WHERE node_id = $1 AND seq > $2 ORDER BY seq LIMIT $3`,
		nodeID, after, limit)
	if err != nil {
		return nil, err
	}
	return pgx.CollectRows(rows, func(row pgx.CollectableRow) (Command, error) { return scan(row) })
}

// Canonical returns the payload bytes that are stored, hashed and sent:
// compact JSON exactly as the panel's JSON encoder (no HTML escaping) writes
// a raw message, so encoding them again changes nothing. Go's encoder always
// writes U+2028 and U+2029 as escapes, which is why plain compacting was not
// enough (Codex review of PR #25). Invalid UTF-8 is refused: a decoder on the
// way could rewrite it.
func Canonical(payload json.RawMessage) ([]byte, error) {
	var compact bytes.Buffer
	if err := json.Compact(&compact, payload); err != nil || compact.Len() == 0 || compact.Bytes()[0] != '{' {
		return nil, fmt.Errorf("%w: payload must be a JSON object", ErrInvalid)
	}
	if !utf8.Valid(compact.Bytes()) {
		return nil, fmt.Errorf("%w: payload must be valid UTF-8", ErrInvalid)
	}
	var out bytes.Buffer
	encoder := json.NewEncoder(&out)
	encoder.SetEscapeHTML(false)
	if err := encoder.Encode(json.RawMessage(compact.Bytes())); err != nil {
		return nil, fmt.Errorf("%w: payload cannot be encoded", ErrInvalid)
	}
	return bytes.TrimSuffix(out.Bytes(), []byte{'\n'}), nil
}

// Checksum is the hex SHA-256 a node checks against the payload bytes.
func Checksum(payload []byte) string {
	sum := sha256.Sum256(payload)
	return hex.EncodeToString(sum[:])
}

// Retention is the history cleanup policy (ADR-0021, R19): commands with a
// known outcome older than Age and beyond the last KeepLast numbers of a
// node are removed, Batch at a time.
type Retention struct {
	Age      time.Duration
	KeepLast int
	Batch    int
}

// DefaultRetention: 30 days and never the last 1 000 commands of a node
// (agreed by the owner 2026-12-01 as preliminary until R10).
var DefaultRetention = Retention{Age: 30 * 24 * time.Hour, KeepLast: 1000, Batch: 1000}

// Purge removes old finished commands and returns how many. Only commands
// with a known outcome go: applied, failed (also those resolved from
// needs_check, aged from the resolution) and expired; needs_check waits for
// reconciliation, unfinished ones are never removed. It reads the node's counter without locking the node row,
// so queuing and delivery go on meanwhile; numbers are never reused (the
// counter only grows). Each batch is audited, without payloads.
func (s *Store) Purge(ctx context.Context, r Retention) (int, error) {
	if r.Age <= 0 || r.KeepLast < 0 || r.Batch < 1 {
		return 0, fmt.Errorf("%w: retention age and batch must be positive, keep-last not negative", ErrInvalid)
	}
	rows, err := s.pool.Query(ctx, `SELECT id FROM mimas.nodes ORDER BY id`)
	if err != nil {
		return 0, err
	}
	nodeIDs, err := pgx.CollectRows(rows, pgx.RowTo[string])
	if err != nil {
		return 0, err
	}
	total := 0
	for _, nodeID := range nodeIDs {
		for {
			var removed []int64
			err := pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
				rows, err := tx.Query(ctx, `DELETE FROM mimas.commands WHERE id IN (
					SELECT c.id FROM mimas.commands c WHERE c.node_id = $1 AND c.state IN ('applied', 'failed', 'expired')
						AND greatest(c.finished_at, c.resolved_at) < now() - $2::interval
						AND c.seq <= (SELECT command_seq FROM mimas.nodes WHERE id = $1) - $3
					ORDER BY c.seq LIMIT $4 FOR UPDATE SKIP LOCKED)
					RETURNING seq`, nodeID, interval(r.Age), r.KeepLast, r.Batch)
				if err != nil {
					return err
				}
				removed, err = pgx.CollectRows(rows, pgx.RowTo[int64])
				if err != nil || len(removed) == 0 {
					return err
				}
				return audit.Record(ctx, tx, audit.Event{Action: "command.purge", TargetKind: "node", TargetID: nodeID,
					Details: map[string]any{"count": len(removed), "up_to_seq": slices.Max(removed)}})
			})
			if err != nil {
				return total, err
			}
			total += len(removed)
			if len(removed) < r.Batch {
				break
			}
		}
	}
	return total, nil
}

// expire finishes the overdue unfinished commands of one node (or of every
// node with nil), only those in ids when ids is not nil, and returns their
// ids: a queued one as expired (never delivered, never to be run), a
// delivered one as needs_check (it may have run). The deadline is compared
// with the current time of the statement (clock_timestamp), not with the
// start of the transaction, which may have waited. The rows are locked in
// sequence order, as delivery locks them, and the outcome is chosen from
// the row as it is after any delivery that held it: PostgreSQL re-reads a
// row changed while the statement waited for it. One audit record per
// node, by the system.
func expire(ctx context.Context, tx pgx.Tx, nodeID *string, ids []string) ([]string, error) {
	rows, err := tx.Query(ctx, `WITH due AS (
			SELECT id FROM mimas.commands WHERE node_id = coalesce($1::uuid, node_id)
				AND ($2::uuid[] IS NULL OR id = ANY($2::uuid[]))
				AND finished_at IS NULL AND deadline <= clock_timestamp()
			ORDER BY node_id, seq FOR UPDATE)
		UPDATE mimas.commands c SET
			state = CASE WHEN c.state = 'queued' THEN 'expired' ELSE 'needs_check' END,
			finished_at = clock_timestamp(),
			reason = CASE WHEN c.state = 'queued' THEN 'the deadline passed before delivery'
				ELSE 'the deadline passed without a result' END
		FROM due WHERE c.id = due.id AND c.finished_at IS NULL
		RETURNING c.id, c.node_id, c.seq, c.state`, nodeID, ids)
	if err != nil {
		return nil, err
	}
	type outcome struct {
		id    string
		node  string
		seq   int64
		state string
	}
	done, err := pgx.CollectRows(rows, func(row pgx.CollectableRow) (outcome, error) {
		var o outcome
		return o, row.Scan(&o.id, &o.node, &o.seq, &o.state)
	})
	if err != nil || len(done) == 0 {
		return nil, err
	}
	finished := make([]string, 0, len(done))
	for _, o := range done {
		finished = append(finished, o.id)
	}
	byNode := map[string]map[string][]int64{}
	var order []string
	for _, o := range done {
		if byNode[o.node] == nil {
			byNode[o.node] = map[string][]int64{StateExpired: {}, StateNeedsCheck: {}}
			order = append(order, o.node)
		}
		byNode[o.node][o.state] = append(byNode[o.node][o.state], o.seq)
	}
	slices.Sort(order)
	system := audit.Actor{Kind: audit.ActorSystem}
	for _, node := range order {
		seqs := byNode[node]
		slices.Sort(seqs[StateExpired])
		slices.Sort(seqs[StateNeedsCheck])
		if err := audit.Record(ctx, tx, audit.Event{Action: "command.expire", TargetKind: "node", TargetID: node, Actor: &system,
			Details: map[string]any{"expired_seqs": seqs[StateExpired], "needs_check_seqs": seqs[StateNeedsCheck]}}); err != nil {
			return nil, err
		}
	}
	return finished, nil
}

// ExpireDue finishes every overdue unfinished command (ADR-0021 Н2); a
// background job runs it. Delivery checks the deadline of the commands it
// has locked itself, so an overdue command is never sent even when this has
// not run yet.
func (s *Store) ExpireDue(ctx context.Context) error {
	return pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		if _, err := expire(ctx, tx, nil, nil); err != nil {
			return err
		}
		s.stage(ctx, tx, "expired")
		return nil
	})
}

// Resolution is the outcome given to a needs_check command.
type Resolution struct {
	CommandID string
	Seq       int64
	State     string // applied or failed
	Basis     string // what the outcome rests on
	Reason    string
}

func (r Resolution) check(byAdmin bool) error {
	if r.State != StateApplied && r.State != StateFailed {
		return fmt.Errorf("%w: state must be applied or failed", ErrInvalid)
	}
	if len([]rune(r.Reason)) > maxReasonChars {
		return fmt.Errorf("%w: reason must be at most %d characters", ErrInvalid, maxReasonChars)
	}
	if byAdmin {
		if n := len([]rune(r.Basis)); n < 1 || n > maxBasisChars {
			return fmt.Errorf("%w: basis must be 1-%d characters", ErrInvalid, maxBasisChars)
		}
		if r.Reason == "" {
			return fmt.Errorf("%w: a reason is required", ErrInvalid)
		}
	} else if r.Basis != BasisJournal {
		return fmt.Errorf("%w: a node reconciles only from its journal (basis %q)", ErrInvalid, BasisJournal)
	}
	if !uuidPattern.MatchString(r.CommandID) {
		return ErrNotFound
	}
	return nil
}

// Reconcile records the outcome a node established for one of its
// needs_check commands from its durable journal (ADR-0021 Н1). A command
// in any other state is a conflict; the same outcome from the node again
// changes nothing. A node that cannot establish the outcome sends nothing,
// and the command stays needs_check.
func (s *Store) Reconcile(ctx context.Context, guard Guard, nodeID string, r Resolution) error {
	if err := r.check(false); err != nil {
		return err
	}
	return s.resolve(ctx, guard, nodeID, ResolvedByNode, nodeID, "command.reconcile", r)
}

// Resolve closes a needs_check command by hand: an administrator (the actor
// of ctx) states the outcome, a reason and a basis. It is recorded as the
// administrator's decision, not the node's, and nothing else happens: the
// command is not queued again and no right changes.
func (s *Store) Resolve(ctx context.Context, nodeID string, r Resolution) error {
	actor := audit.ActorFrom(ctx)
	if actor.Kind != audit.ActorAdmin || actor.ID == "" {
		return ErrNotAdmin
	}
	if err := r.check(true); err != nil {
		return err
	}
	return s.resolve(ctx, nil, nodeID, ResolvedByAdmin, actor.ID, "command.resolve", r)
}

func (s *Store) resolve(ctx context.Context, guard Guard, nodeID, byKind, by, action string, r Resolution) error {
	return pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		if err := check(ctx, tx, guard); err != nil {
			return err
		}
		var owner, state, kindNow, basisNow string
		var seq int64
		err := tx.QueryRow(ctx, `SELECT node_id, seq, state, coalesce(resolved_by_kind, ''), coalesce(resolution_basis, '')
			FROM mimas.commands WHERE id = $1 FOR UPDATE`, r.CommandID).Scan(&owner, &seq, &state, &kindNow, &basisNow)
		if errors.Is(err, pgx.ErrNoRows) {
			return ErrNotFound
		}
		if err != nil {
			return err
		}
		switch {
		case owner != nodeID:
			return ErrForbidden
		case seq != r.Seq:
			return fmt.Errorf("%w: the command has seq %d", ErrConflict, seq)
		case state == r.State && kindNow == byKind && basisNow == r.Basis:
			return nil // the same resolution again
		case state != StateNeedsCheck:
			return fmt.Errorf("%w: the command is %s, not waiting for a check", ErrConflict, state)
		}
		if _, err := tx.Exec(ctx, `UPDATE mimas.commands SET state = $2, resolved_at = now(), resolved_by_kind = $3,
			resolved_by = $4, resolution_basis = $5, resolution_reason = nullif($6, '') WHERE id = $1`,
			r.CommandID, r.State, byKind, by, r.Basis, r.Reason); err != nil {
			return err
		}
		return audit.Record(ctx, tx, audit.Event{Action: action, TargetKind: "command", TargetID: r.CommandID, Outcome: r.State,
			Details: map[string]any{"node_id": nodeID, "seq": seq, "basis": r.Basis, "reason": r.Reason, "resolved_by_kind": byKind}})
	})
}

// RestoredReason is the reason of a command a restore left for a check.
const RestoredReason = "restored from a backup: it may have been delivered and run after the copy was made"

// MarkRestored finishes every open command of a restored copy as
// needs_check with the restore's id, in tx, the transaction that sets the
// recovery mark (ADR-0024 п. 3). A queued command keeps delivered_at empty:
// the restored panel never delivered it. Nothing is sent again; the node
// reconciles each from its journal or an administrator closes it by hand.
// It returns how many commands it finished.
func MarkRestored(ctx context.Context, tx pgx.Tx, restoreID string) (int64, error) {
	tag, err := tx.Exec(ctx, `UPDATE mimas.commands SET state = 'needs_check', finished_at = clock_timestamp(),
		restore_id = $1, reason = $2, blocked_reason = NULL WHERE finished_at IS NULL`, restoreID, RestoredReason)
	if err != nil {
		return 0, err
	}
	return tag.RowsAffected(), nil
}
