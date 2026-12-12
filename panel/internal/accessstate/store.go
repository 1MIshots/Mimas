// Package accessstate keeps the Access State of engine instances on the
// panel (ADR-0011, ADR-0020, MIM-CFG-004): which rights each instance must
// apply, a monotonic version with a delta per change, the hash of every
// version, and the version the node confirmed. It holds no secrets.
//
// In A1 every node has one engine instance, InstanceName, created on its
// first hello, and every active right is in the set of every instance.
package accessstate

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/access"
	"github.com/1mishots/mimas/panel/internal/recovery"
)

const (
	// InstanceName is the one engine instance of a node in A1.
	InstanceName = "xray"
	// MaxDeltasPerPull bounds one answer; the node pulls again for more.
	MaxDeltasPerPull = 100
	// instancesLock: a change of a right holds it shared, the creation of an
	// instance exclusively, so a new instance is built from every committed
	// right and a change that starts later already sees the instance.
	instancesLock = "mimas.access_instances"
)

// KeepDeltas is how many recent deltas an instance keeps; a node at an
// older version receives a snapshot. A variable only for tests.
var KeepDeltas int64 = 1000

var (
	ErrNotFound     = errors.New("engine instance not found")
	ErrInvalid      = errors.New("invalid access state request")
	ErrReconcile    = errors.New("the node is at a version the panel does not have")
	ErrHashMismatch = errors.New("the hash does not match the panel's hash of this version")
	ErrStale        = errors.New("the version is older than the panel keeps")
	hashPattern     = regexp.MustCompile(`^[0-9a-f]{64}$`)
	uuidPattern     = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
	instancePattern = regexp.MustCompile(`^[a-z0-9][a-z0-9_-]{0,31}$`)
)

// Guard is a check run first inside a transaction made on a node's behalf
// (nodes.Store.Guard); nil checks nothing.
type Guard = func(ctx context.Context, tx pgx.Tx) error

type Store struct{ pool *pgxpool.Pool }

func New(pool *pgxpool.Pool) *Store { return &Store{pool: pool} }

func check(ctx context.Context, tx pgx.Tx, guard Guard) error {
	if guard == nil {
		return nil
	}
	return guard(ctx, tx)
}

// Changed brings the entry of one right up to date on every engine
// instance. It runs inside the transaction that changed the right
// (entitlements.Store.Apply), after the change.
func Changed(ctx context.Context, tx pgx.Tx, entitlementID string) error {
	if _, err := tx.Exec(ctx, `SELECT pg_advisory_xact_lock_shared(hashtextextended($1, 0))`, instancesLock); err != nil {
		return err
	}
	var userID, state string
	var version int64
	var until *time.Time
	var quota *int64
	if err := tx.QueryRow(ctx, `SELECT user_id, state, version, valid_until, quota_bytes FROM mimas.entitlements WHERE id = $1`,
		entitlementID).Scan(&userID, &state, &version, &until, &quota); err != nil {
		return err
	}
	var desired *string
	if state == "active" {
		line := string(access.NewEntry(entitlementID, userID, version, until, quota).Line())
		desired = &line
	}
	// Instances in a fixed order, so changes of different rights wait for
	// each other without a cycle.
	rows, err := tx.Query(ctx, `SELECT engine_instance_id FROM mimas.access_states ORDER BY engine_instance_id FOR UPDATE`)
	if err != nil {
		return err
	}
	instances, err := pgx.CollectRows(rows, pgx.RowTo[string])
	if err != nil {
		return err
	}
	for _, instance := range instances {
		if err := put(ctx, tx, instance, entitlementID, desired); err != nil {
			return err
		}
	}
	return nil
}

// put sets the entry of one right on one locked instance; a real change
// makes a new version with one delta.
func put(ctx context.Context, tx pgx.Tx, instance, entitlementID string, desired *string) error {
	var current *string
	err := tx.QueryRow(ctx, `SELECT entry FROM mimas.access_entries WHERE engine_instance_id = $1 AND entitlement_id = $2`,
		instance, entitlementID).Scan(&current)
	if err != nil && !errors.Is(err, pgx.ErrNoRows) {
		return err
	}
	if (current == nil && desired == nil) || (current != nil && desired != nil && *current == *desired) {
		return nil
	}
	var op access.Op
	if desired != nil {
		var e access.Entry
		if err := json.Unmarshal([]byte(*desired), &e); err != nil {
			return err
		}
		op = access.Op{Op: access.OpPut, Entry: &e}
	} else {
		op = access.Op{Op: access.OpRemove, EntitlementID: entitlementID}
	}
	ops, err := json.Marshal([]access.Op{op})
	if err != nil {
		return err
	}
	var seq, base int64
	if err := tx.QueryRow(ctx, `SELECT seq, base_seq FROM mimas.access_states WHERE engine_instance_id = $1`, instance).Scan(&seq, &base); err != nil {
		return err
	}
	next := seq + 1
	if _, err := tx.Exec(ctx, `INSERT INTO mimas.access_entries (engine_instance_id, entitlement_id, entry, changed_seq)
		VALUES ($1, $2, $3, $4) ON CONFLICT (engine_instance_id, entitlement_id) DO UPDATE SET entry = EXCLUDED.entry,
		changed_seq = EXCLUDED.changed_seq`, instance, entitlementID, desired, next); err != nil {
		return err
	}
	hash, err := hashOf(ctx, tx, instance)
	if err != nil {
		return err
	}
	if _, err := tx.Exec(ctx, `INSERT INTO mimas.access_deltas (engine_instance_id, seq, ops, hash) VALUES ($1, $2, $3, $4)`,
		instance, next, string(ops), hash); err != nil {
		return err
	}
	if _, err := tx.Exec(ctx, `UPDATE mimas.access_states SET seq = $2, hash = $3 WHERE engine_instance_id = $1`, instance, next, hash); err != nil {
		return err
	}
	if next-base > KeepDeltas {
		newBase := next - KeepDeltas
		if _, err := tx.Exec(ctx, `UPDATE mimas.access_states SET base_seq = $2,
			base_hash = (SELECT hash FROM mimas.access_deltas WHERE engine_instance_id = $1 AND seq = $2) WHERE engine_instance_id = $1`,
			instance, newBase); err != nil {
			return err
		}
		if _, err := tx.Exec(ctx, `DELETE FROM mimas.access_deltas WHERE engine_instance_id = $1 AND seq <= $2`, instance, newBase); err != nil {
			return err
		}
	}
	return nil
}

// hashOf is the hash of the instance's current set (access.Set.Hash): the
// entries in increasing entitlement_id order (uuid order is the order of
// their lowercase text), each followed by a newline.
func hashOf(ctx context.Context, tx pgx.Tx, instance string) (string, error) {
	rows, err := tx.Query(ctx, `SELECT entry FROM mimas.access_entries WHERE engine_instance_id = $1 AND entry IS NOT NULL
		ORDER BY entitlement_id`, instance)
	if err != nil {
		return "", err
	}
	lines, err := pgx.CollectRows(rows, pgx.RowTo[string])
	if err != nil {
		return "", err
	}
	sum := sha256.New()
	for _, line := range lines {
		sum.Write([]byte(line))
		sum.Write([]byte{'\n'})
	}
	return hex.EncodeToString(sum.Sum(nil)), nil
}

// Ensure creates the node's engine instance on its first hello, its set
// built from every active right at version 1.
func (s *Store) Ensure(ctx context.Context, guard Guard, nodeID string) error {
	return pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		if err := check(ctx, tx, guard); err != nil {
			return err
		}
		found := func() (bool, error) {
			var exists bool
			err := tx.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM mimas.engine_instances WHERE node_id = $1 AND name = $2)`,
				nodeID, InstanceName).Scan(&exists)
			return exists, err
		}
		if exists, err := found(); err != nil || exists {
			return err
		}
		if _, err := tx.Exec(ctx, `SELECT pg_advisory_xact_lock(hashtextextended($1, 0))`, instancesLock); err != nil {
			return err
		}
		if exists, err := found(); err != nil || exists { // a parallel hello made it
			return err
		}
		var instance string
		if err := tx.QueryRow(ctx, `INSERT INTO mimas.engine_instances (node_id, name) VALUES ($1, $2) RETURNING id`,
			nodeID, InstanceName).Scan(&instance); err != nil {
			return err
		}
		// Every committed active right; none changes now (the lock above).
		rows, err := tx.Query(ctx, `SELECT id, user_id, version, valid_until, quota_bytes FROM mimas.entitlements
			WHERE state = 'active' ORDER BY id`)
		if err != nil {
			return err
		}
		set := access.Set{}
		var id, userID string
		var version int64
		var until *time.Time
		var quota *int64
		if _, err := pgx.ForEachRow(rows, []any{&id, &userID, &version, &until, &quota}, func() error {
			set[id] = access.NewEntry(id, userID, version, until, quota)
			return nil
		}); err != nil {
			return err
		}
		hash := set.Hash()
		if _, err := tx.Exec(ctx, `INSERT INTO mimas.access_states (engine_instance_id, seq, hash, base_seq, base_hash, recovery_snapshot)
			SELECT $1, 1, $2, 1, $2, CASE WHEN pending_restore IS NOT NULL THEN 0 END
			FROM mimas.nodes WHERE id = $3`, instance, hash, nodeID); err != nil {
			return err
		}
		for _, e := range set.Entries() {
			if _, err := tx.Exec(ctx, `INSERT INTO mimas.access_entries (engine_instance_id, entitlement_id, entry, changed_seq)
				VALUES ($1, $2, $3, 1)`, instance, e.EntitlementID, string(e.Line())); err != nil {
				return err
			}
		}
		return nil
	})
}

// Delta is one version of the set: the ops that lead to it and its hash.
type Delta struct {
	Seq  int64           `json:"seq"`
	Ops  json.RawMessage `json:"ops"`
	Hash string          `json:"hash"`
}

// Pull modes.
const (
	ModeCurrent  = "current"
	ModeDeltas   = "deltas"
	ModeSnapshot = "snapshot"
)

// Reply is the answer to a node at version Seq with hash Hash.
type Reply struct {
	Epoch   int64             `json:"control_epoch"` // ADR-0014, read in the same transaction
	Mode    string            `json:"mode"`
	Seq     int64             `json:"seq"`
	Hash    string            `json:"hash"`
	Deltas  []Delta           `json:"deltas,omitempty"`
	Entries []json.RawMessage `json:"entries,omitempty"`
}

type state struct {
	snapshot           *int64
	instance           string
	seq, base, applied int64
	hash, baseHash     string
}

// Both a recovery pull and its confirmation can write the instance.
// Take the write lock up front to avoid concurrent lock upgrades.
func locate(ctx context.Context, tx pgx.Tx, nodeID, name string) (state, error) {
	var st state
	err := tx.QueryRow(ctx, `SELECT s.engine_instance_id, s.seq, s.hash, s.base_seq, s.base_hash, s.applied_seq, s.recovery_snapshot
		FROM mimas.access_states s JOIN mimas.engine_instances i ON i.id = s.engine_instance_id
		WHERE i.node_id = $1 AND i.name = $2 FOR UPDATE OF s`, nodeID, name).
		Scan(&st.instance, &st.seq, &st.hash, &st.base, &st.baseHash, &st.applied, &st.snapshot)
	if errors.Is(err, pgx.ErrNoRows) {
		return state{}, ErrNotFound
	}
	return st, err
}

// hashAt is the panel's hash of version seq, if it still knows it.
func hashAt(ctx context.Context, tx pgx.Tx, st state, seq int64) (string, bool, error) {
	// A version older than the base has no delta row any more (deleted in
	// the transaction that moved the base): the lookup below says unknown.
	switch {
	case seq == st.base:
		return st.baseHash, true, nil
	case seq == st.seq:
		return st.hash, true, nil
	}
	var hash string
	err := tx.QueryRow(ctx, `SELECT hash FROM mimas.access_deltas WHERE engine_instance_id = $1 AND seq = $2`, st.instance, seq).Scan(&hash)
	if errors.Is(err, pgx.ErrNoRows) {
		return "", false, nil
	}
	return hash, err == nil, err
}

func validate(name string, seq int64, hash string) error {
	switch {
	case !instancePattern.MatchString(name):
		return fmt.Errorf("%w: engine_instance", ErrInvalid)
	case seq < 0:
		return fmt.Errorf("%w: seq must not be negative", ErrInvalid)
	case seq == 0 && hash != "":
		return fmt.Errorf("%w: a node at version 0 has no hash", ErrInvalid)
	case seq > 0 && !hashPattern.MatchString(hash):
		return fmt.Errorf("%w: hash must be 64 lowercase hex digits", ErrInvalid)
	}
	return nil
}

// Pull answers a node at version seq with hash: nothing (current), the
// deltas after its version, or a snapshot when its version is 0, older
// than the kept deltas, or its hash differs from the panel's hash of that
// version. A node ahead of the panel gets ErrReconcile: the panel may have
// been restored from an old copy (§4.2), and nothing is handed out.
func (s *Store) Pull(ctx context.Context, guard Guard, nodeID, name string, seq int64, hash string) (Reply, error) {
	if err := validate(name, seq, hash); err != nil {
		return Reply{}, err
	}
	var r Reply
	err := pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		r = Reply{}
		if err := check(ctx, tx, guard); err != nil {
			return err
		}
		// ADR-0024 п. 3: nothing is handed out in recovery mode.
		if err := recovery.Refuse(ctx, tx); err != nil {
			return err
		}
		if err := tx.QueryRow(ctx, `SELECT epoch FROM mimas.control_epoch`).Scan(&r.Epoch); err != nil {
			return err
		}
		if _, err := recovery.AllowSnapshot(ctx, tx, nodeID); err != nil {
			return err
		}
		st, err := locate(ctx, tx, nodeID, name)
		if err != nil {
			return err
		}
		if seq > st.seq {
			return ErrReconcile
		}
		r.Seq, r.Hash = st.seq, st.hash
		known, ok, err := hashAt(ctx, tx, st, seq)
		if err != nil {
			return err
		}
		switch {
		case st.snapshot != nil || seq == 0 || !ok || known != hash:
			r.Mode = ModeSnapshot
			if st.snapshot != nil && *st.snapshot != st.seq {
				if _, err := tx.Exec(ctx, `UPDATE mimas.access_states SET recovery_snapshot = seq WHERE engine_instance_id = $1`, st.instance); err != nil {
					return err
				}
			}
			rows, err := tx.Query(ctx, `SELECT entry FROM mimas.access_entries WHERE engine_instance_id = $1 AND entry IS NOT NULL
				ORDER BY entitlement_id`, st.instance)
			if err != nil {
				return err
			}
			lines, err := pgx.CollectRows(rows, pgx.RowTo[string])
			if err != nil {
				return err
			}
			r.Entries = make([]json.RawMessage, 0, len(lines))
			for _, line := range lines {
				r.Entries = append(r.Entries, json.RawMessage(line))
			}
		case seq == st.seq:
			r.Mode = ModeCurrent
		default:
			r.Mode = ModeDeltas
			rows, err := tx.Query(ctx, `SELECT seq, ops, hash FROM mimas.access_deltas WHERE engine_instance_id = $1 AND seq > $2
				ORDER BY seq LIMIT $3`, st.instance, seq, MaxDeltasPerPull)
			if err != nil {
				return err
			}
			r.Deltas, err = pgx.CollectRows(rows, func(row pgx.CollectableRow) (Delta, error) {
				var d Delta
				var ops string
				err := row.Scan(&d.Seq, &ops, &d.Hash)
				d.Ops = json.RawMessage(ops)
				return d, err
			})
			if err != nil {
				return err
			}
		}
		return nil
	})
	if err != nil {
		return Reply{}, err
	}
	return r, nil
}

// Applied records that the node applied version seq with hash. Only a hash
// equal to the panel's hash of that version is recorded; an older version
// than already recorded changes nothing.
func (s *Store) Applied(ctx context.Context, guard Guard, nodeID, name string, seq int64, hash string) error {
	if err := validate(name, seq, hash); err != nil {
		return err
	}
	if seq == 0 {
		return fmt.Errorf("%w: seq must be positive", ErrInvalid)
	}
	return pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		if err := check(ctx, tx, guard); err != nil {
			return err
		}
		returning, err := recovery.AllowSnapshot(ctx, tx, nodeID)
		if err != nil {
			return err
		}
		st, err := locate(ctx, tx, nodeID, name)
		if err != nil {
			return err
		}
		if seq > st.seq {
			return ErrReconcile
		}
		known, ok, err := hashAt(ctx, tx, st, seq)
		switch {
		case err != nil:
			return err
		case !ok:
			return ErrStale
		case known != hash:
			return ErrHashMismatch
		case st.snapshot != nil && (*st.snapshot != seq || st.seq != seq):
			return ErrStale
		case seq <= st.applied:
			return nil
		}
		_, err = tx.Exec(ctx, `UPDATE mimas.access_states SET applied_seq = $2, applied_hash = $3, applied_at = now(), recovery_snapshot = NULL
			WHERE engine_instance_id = $1`, st.instance, seq, hash)
		if err == nil && returning {
			_, err = tx.Exec(ctx, `UPDATE mimas.nodes SET pending_restore = NULL WHERE id = $1 AND NOT EXISTS (
				SELECT 1 FROM mimas.engine_instances i JOIN mimas.access_states s ON s.engine_instance_id = i.id
				WHERE i.node_id = $1 AND s.recovery_snapshot IS NOT NULL)`, nodeID)
		}
		return err
	})
}

// InstanceStatus is what the panel knows of one engine instance.
type InstanceStatus struct {
	Name       string     `json:"engine_instance"`
	Seq        int64      `json:"seq"`
	Hash       string     `json:"hash"`
	AppliedSeq int64      `json:"applied_seq"`
	AppliedAt  *time.Time `json:"applied_at"`
	InSync     bool       `json:"in_sync"`
	Rights     []Right    `json:"rights"`
}

// Right is the state of one right on an instance (ADR-0011): granted or
// denied since version Since, and whether the node confirmed a version at
// least that new. "Disconnection confirmed" needs the engine (phase B/C).
type Right struct {
	EntitlementID string `json:"entitlement_id"`
	Integration   string `json:"integration"`
	ExternalID    string `json:"external_id"`
	State         string `json:"state"` // granted | denied
	Since         int64  `json:"since_seq"`
	Confirmed     bool   `json:"confirmed"`
	// LeaseExpiresAt is the end of the last AuthorizationLease issued to
	// the node for the right (ADR-0013), if any.
	LeaseExpiresAt *time.Time `json:"lease_expires_at"`
}

// Status returns the instances of a node and a page of the rights that are
// or were in their sets: at most limit rights after the right after, in
// entitlement_id order.
func (s *Store) Status(ctx context.Context, nodeID, after string, limit int) ([]InstanceStatus, error) {
	if after != "" && !uuidPattern.MatchString(after) {
		return nil, fmt.Errorf("%w: after must be an entitlement id", ErrInvalid)
	}
	var exists bool
	if !uuidPattern.MatchString(nodeID) {
		return nil, ErrNotFound
	}
	if err := s.pool.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM mimas.nodes WHERE id = $1)`, nodeID).Scan(&exists); err != nil {
		return nil, err
	}
	if !exists {
		return nil, ErrNotFound
	}
	rows, err := s.pool.Query(ctx, `SELECT s.engine_instance_id, i.name, s.seq, s.hash, s.applied_seq, s.applied_at
		FROM mimas.access_states s JOIN mimas.engine_instances i ON i.id = s.engine_instance_id
		WHERE i.node_id = $1 ORDER BY i.name`, nodeID)
	if err != nil {
		return nil, err
	}
	type row struct {
		id string
		st InstanceStatus
	}
	list, err := pgx.CollectRows(rows, func(r pgx.CollectableRow) (row, error) {
		var x row
		err := r.Scan(&x.id, &x.st.Name, &x.st.Seq, &x.st.Hash, &x.st.AppliedSeq, &x.st.AppliedAt)
		x.st.InSync = x.st.AppliedSeq == x.st.Seq
		return x, err
	})
	if err != nil {
		return nil, err
	}
	out := make([]InstanceStatus, 0, len(list))
	for _, x := range list {
		rows, err := s.pool.Query(ctx, `SELECT a.entitlement_id, coalesce(e.integration, ''), coalesce(e.external_id, ''),
			a.entry IS NOT NULL, a.changed_seq, l.expires_at FROM mimas.access_entries a
			JOIN mimas.entitlements e ON e.id = a.entitlement_id
			JOIN mimas.engine_instances i ON i.id = a.engine_instance_id
			LEFT JOIN mimas.authorization_leases l ON l.node_id = i.node_id AND l.entitlement_id = a.entitlement_id
			WHERE a.engine_instance_id = $1 AND ($2 = '' OR a.entitlement_id::text > $2) ORDER BY a.entitlement_id LIMIT $3`,
			x.id, after, limit)
		if err != nil {
			return nil, err
		}
		x.st.Rights, err = pgx.CollectRows(rows, func(r pgx.CollectableRow) (Right, error) {
			var right Right
			var granted bool
			err := r.Scan(&right.EntitlementID, &right.Integration, &right.ExternalID, &granted, &right.Since, &right.LeaseExpiresAt)
			right.State = "denied"
			if granted {
				right.State = "granted"
			}
			right.Confirmed = x.st.AppliedSeq >= right.Since
			return right, err
		})
		if err != nil {
			return nil, err
		}
		out = append(out, x.st)
	}
	return out, nil
}

// Behind lists the instances of a node whose version is newer than the one
// the node confirmed: the stream tells the node to pull.
func (s *Store) Behind(ctx context.Context, nodeID string) (map[string]int64, error) {
	rows, err := s.pool.Query(ctx, `SELECT i.name, s.seq FROM mimas.access_states s JOIN mimas.engine_instances i ON i.id = s.engine_instance_id
		WHERE i.node_id = $1 AND s.seq > s.applied_seq`, nodeID)
	if err != nil {
		return nil, err
	}
	out := map[string]int64{}
	var name string
	var seq int64
	_, err = pgx.ForEachRow(rows, []any{&name, &seq}, func() error { out[name] = seq; return nil })
	return out, err
}
