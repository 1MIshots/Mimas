// Package usage is the panel's usage ledger (ADR-0012, MIM-QUOTA-001,
// A1 step 7), the PostgreSQL form of the A0-06 panel model: a node's usage
// batches are unique by (node, seq), applied strictly in order exactly once,
// and checked against the cumulative counter chain of each (node, counter
// epoch, right). A lost record marks a right's usage as uncertain: its tail
// is unknown and never counted as free. The node drops a batch only after
// the acknowledgement, which is sent after the transaction commits.
package usage

import (
	"context"
	"errors"
	"fmt"
	"math"
	"regexp"
	"slices"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

// Batch kinds (A0-06 journal).
const (
	KindUsage = "usage"
	KindFinal = "final" // the last reading after a confirmed removal from the engine
	KindLost  = "lost"  // a counter epoch ended without a durable final reading
)

// MaxBatches bounds one delivery so that it fits the control endpoint's
// 64 KiB request limit; the node sends the rest next time.
const MaxBatches = 128

var (
	ErrInvalid = errors.New("invalid usage batch")
	// ErrConflict: a stored sequence number came again with other content.
	ErrConflict = errors.New("usage batch already stored with different content")
	// ErrChain: the cumulative counters do not continue the stored chain.
	ErrChain = errors.New("cumulative counter chain mismatch")
	// ErrForeignRight: the node reports a right that was never in its
	// Access State.
	ErrForeignRight = errors.New("usage for a right that was never in this node's access state")
	uuidPattern     = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
)

// Batch is one durable usage record of a node's journal.
type Batch struct {
	Seq           int64  `json:"seq"`
	CounterEpoch  int64  `json:"counter_epoch"`
	EngineRun     string `json:"engine_run"`
	EntitlementID string `json:"entitlement_id"`
	Kind          string `json:"kind"`
	Up            int64  `json:"up"`
	Down          int64  `json:"down"`
	CumUp         int64  `json:"cum_up"`
	CumDown       int64  `json:"cum_down"`
}

func (b Batch) validate() error {
	switch {
	case b.Seq < 1 || b.CounterEpoch < 1:
		return fmt.Errorf("%w: seq and counter_epoch must be positive", ErrInvalid)
	case b.EngineRun == "" || len(b.EngineRun) > 64:
		return fmt.Errorf("%w: engine_run must be 1-64 bytes", ErrInvalid)
	case !uuidPattern.MatchString(b.EntitlementID):
		return fmt.Errorf("%w: entitlement_id must be a lowercase UUID", ErrInvalid)
	case b.Kind != KindUsage && b.Kind != KindFinal && b.Kind != KindLost:
		return fmt.Errorf("%w: kind must be usage, final or lost", ErrInvalid)
	case b.Up < 0 || b.Down < 0 || b.CumUp < b.Up || b.CumDown < b.Down:
		return fmt.Errorf("%w: bytes must not be negative and cumulative counters cover the delta", ErrInvalid)
	case b.Kind == KindLost && (b.Up != 0 || b.Down != 0):
		return fmt.Errorf("%w: a lost record carries no bytes", ErrInvalid)
	}
	return nil
}

// Guard is a check run first inside the transaction on a node's behalf
// (nodes.Store.Guard); nil checks nothing.
type Guard = func(ctx context.Context, tx pgx.Tx) error

type Store struct {
	pool *pgxpool.Pool
	// StaleAfter: a node serving a right without a usage delivery for
	// longer makes the right's usage stale (Report).
	StaleAfter time.Duration
}

func New(pool *pgxpool.Pool) *Store { return &Store{pool: pool, StaleAfter: DefaultStaleAfter} }

type chainKey struct {
	epoch int64
	right string
}

type counters struct{ up, down int64 }

// Ingest applies a node's batches in sequence order, each exactly once, and
// returns the highest contiguous sequence stored for the node: the node
// drops every batch up to it. A batch already stored must come again with
// the same content; a batch after a gap is not stored (the node resends in
// order). Any error rolls the whole delivery back.
func (s *Store) Ingest(ctx context.Context, guard Guard, nodeID string, batches []Batch) (int64, error) {
	return s.IngestCollected(ctx, guard, nodeID, batches, nil)
}

// Collection marks a successful reading of a node's engine counters
// (ADR-0021 У1): ID numbers the node's readings, Through is the sequence
// number of the reading's last batch, or of the last batch before it when
// the reading produced none (a confirmed zero).
type Collection struct {
	ID      int64 `json:"id"`
	Through int64 `json:"through"`
}

// IngestCollected is Ingest for a delivery that carries the mark of the
// node's latest successful reading, if any. The node's usage becomes fresh
// (collected_at, by the panel's clock) only when the acknowledged sequence
// reaches the reading's last batch, and only for a reading newer than the
// last one that refreshed it: a part of a reading, a gap, the same reading
// sent again after a lost answer, or an older reading delivered late does
// not refresh it (Codex review of the chain #28-#33: the first part of a
// reading made every right of the node a fresh, confirmed zero). The
// freshness is for display and changes nothing else.
func (s *Store) IngestCollected(ctx context.Context, guard Guard, nodeID string, batches []Batch, c *Collection) (int64, error) {
	if len(batches) > MaxBatches {
		return 0, fmt.Errorf("%w: at most %d batches per delivery", ErrInvalid, MaxBatches)
	}
	if c != nil && (c.ID < 1 || c.Through < 0) {
		return 0, fmt.Errorf("%w: a reading needs an id from 1 and a last batch from 0", ErrInvalid)
	}
	for _, b := range batches {
		if err := b.validate(); err != nil {
			return 0, err
		}
	}
	ordered := slices.Clone(batches)
	slices.SortStableFunc(ordered, func(a, b Batch) int { return int(min(max(a.Seq-b.Seq, -1), 1)) })
	var acked int64
	err := pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		if guard != nil {
			if err := guard(ctx, tx); err != nil {
				return err
			}
		}
		// One delivery of a node at a time: its progress row is the lock.
		if _, err := tx.Exec(ctx, `INSERT INTO mimas.usage_progress (node_id) VALUES ($1) ON CONFLICT (node_id) DO NOTHING`, nodeID); err != nil {
			return err
		}
		var epoch int64
		var seenID *int64 // the reading that last refreshed the node
		// After a restore (A2 step 9д-2б): the batches up to rebaseSeq were
		// skipped, and chains of counter epochs up to rebaseEpoch may take
		// a new base once.
		var rebaseSeq, rebaseEpoch *int64
		if err := tx.QueryRow(ctx, `SELECT acked_seq, counter_epoch, collected_id, rebase_seq, rebase_epoch
			FROM mimas.usage_progress WHERE node_id = $1 FOR UPDATE`,
			nodeID).Scan(&acked, &epoch, &seenID, &rebaseSeq, &rebaseEpoch); err != nil {
			return err
		}
		chains := map[chainKey]counters{}
		lastSeq := map[chainKey]int64{}
		totals := map[string]counters{}
		uncertain := map[string]bool{}
		allowed := map[string]bool{}
		for _, b := range ordered {
			if b.Seq <= acked {
				if err := sameAsStored(ctx, tx, nodeID, b); err != nil {
					return err
				}
				continue
			}
			if b.Seq != acked+1 {
				break // a gap: nothing after it is stored until the node resends in order
			}
			if b.CounterEpoch < epoch {
				return fmt.Errorf("%w: counter epoch %d after epoch %d", ErrChain, b.CounterEpoch, epoch)
			}
			if !allowed[b.EntitlementID] {
				var known bool
				if err := tx.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM mimas.access_entries a
					JOIN mimas.engine_instances i ON i.id = a.engine_instance_id
					WHERE i.node_id = $1 AND a.entitlement_id = $2)`, nodeID, b.EntitlementID).Scan(&known); err != nil {
					return err
				}
				if !known {
					return fmt.Errorf("%w: %s", ErrForeignRight, b.EntitlementID)
				}
				allowed[b.EntitlementID] = true
			}
			key := chainKey{b.CounterEpoch, b.EntitlementID}
			last, seen := chains[key]
			if !seen {
				var stored int64
				err := tx.QueryRow(ctx, `SELECT cum_up, cum_down, last_seq FROM mimas.usage_chains
					WHERE node_id = $1 AND counter_epoch = $2 AND entitlement_id = $3`, nodeID, b.CounterEpoch, b.EntitlementID).
					Scan(&last.up, &last.down, &stored)
				if err != nil && !errors.Is(err, pgx.ErrNoRows) {
					return err
				}
				// A chain running when the batches were skipped takes this
				// reading as its new base once, never below what was
				// counted: a counter of one run does not go down. The skip
				// marked every right of the node uncertain; the bytes
				// between are not counted and not free.
				if rebaseSeq != nil && b.CounterEpoch <= *rebaseEpoch && stored <= *rebaseSeq {
					base := counters{b.CumUp - b.Up, b.CumDown - b.Down}
					if base.up < last.up || base.down < last.down {
						return fmt.Errorf("%w: seq %d of %s in epoch %d starts below the counted chain", ErrChain, b.Seq, b.EntitlementID, b.CounterEpoch)
					}
					last = base
				}
			}
			if b.Up > math.MaxInt64-last.up || b.Down > math.MaxInt64-last.down ||
				b.CumUp != last.up+b.Up || b.CumDown != last.down+b.Down {
				return fmt.Errorf("%w: seq %d of %s in epoch %d", ErrChain, b.Seq, b.EntitlementID, b.CounterEpoch)
			}
			if _, err := tx.Exec(ctx, `INSERT INTO mimas.usage_batches (node_id, seq, counter_epoch, engine_run, entitlement_id,
				kind, up, down, cum_up, cum_down) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)`,
				nodeID, b.Seq, b.CounterEpoch, b.EngineRun, b.EntitlementID, b.Kind, b.Up, b.Down, b.CumUp, b.CumDown); err != nil {
				return err
			}
			chains[key] = counters{b.CumUp, b.CumDown}
			lastSeq[key] = b.Seq
			// The sum over the delivery is checked before every addition:
			// batches of different counter epochs each continue their own
			// chain, yet their sum can still pass the int64 range (Codex
			// review of PR #28).
			t := totals[b.EntitlementID]
			if b.Up > math.MaxInt64-t.up || b.Down > math.MaxInt64-t.down {
				return fmt.Errorf("%w: the usage of %s in one delivery would overflow", ErrInvalid, b.EntitlementID)
			}
			totals[b.EntitlementID] = counters{t.up + b.Up, t.down + b.Down}
			if b.Kind == KindLost {
				uncertain[b.EntitlementID] = true
			}
			acked, epoch = b.Seq, b.CounterEpoch
		}
		for key, c := range chains {
			if _, err := tx.Exec(ctx, `INSERT INTO mimas.usage_chains (node_id, counter_epoch, entitlement_id, cum_up, cum_down, last_seq)
				VALUES ($1, $2, $3, $4, $5, $6) ON CONFLICT (node_id, counter_epoch, entitlement_id)
				DO UPDATE SET cum_up = EXCLUDED.cum_up, cum_down = EXCLUDED.cum_down, last_seq = EXCLUDED.last_seq`,
				nodeID, key.epoch, key.right, c.up, c.down, lastSeq[key]); err != nil {
				return err
			}
		}
		// The ledger rows of rights in one order, so deliveries of two
		// nodes that touch the same rights wait for each other without a
		// cycle.
		for _, right := range lockOrder(totals) {
			t := totals[right]
			var up, down int64
			err := tx.QueryRow(ctx, `INSERT INTO mimas.quota_ledger (entitlement_id) VALUES ($1)
				ON CONFLICT (entitlement_id) DO UPDATE SET updated_at = now() RETURNING up, down`, right).Scan(&up, &down)
			if err != nil {
				return err
			}
			if t.up > math.MaxInt64-up || t.down > math.MaxInt64-down {
				return fmt.Errorf("%w: the usage of %s would overflow", ErrInvalid, right)
			}
			if _, err := tx.Exec(ctx, `UPDATE mimas.quota_ledger SET up = up + $2, down = down + $3,
				uncertain = uncertain OR $4, updated_at = now() WHERE entitlement_id = $1`, right, t.up, t.down, uncertain[right]); err != nil {
				return err
			}
		}
		// Fresh only when every batch of the reading is stored, and only for
		// a reading newer than the one that last refreshed the node: the
		// same reading again (a lost answer) or an older one delivered late
		// changes neither the time nor the stored reading (Codex follow-up
		// 2026-12-02: reading 1 after reading 2 made aged usage confirmed
		// again and moved collected_id back). The node numbers its readings
		// upwards across restarts (R12 for the real agent's journal).
		fresh := c != nil && c.Through <= acked && (seenID == nil || c.ID > *seenID)
		var id *int64
		if fresh {
			id = &c.ID
		}
		_, err := tx.Exec(ctx, `UPDATE mimas.usage_progress SET acked_seq = $2, counter_epoch = $3, updated_at = now(),
			collected_at = CASE WHEN $4 THEN now() ELSE collected_at END,
			collected_id = CASE WHEN $4 THEN $5 ELSE collected_id END WHERE node_id = $1`, nodeID, acked, epoch, fresh, id)
		return err
	})
	if err != nil {
		return 0, err
	}
	return acked, nil
}

// lockOrder returns the rights of a delivery in the one order their ledger
// rows are locked in: sorted, never the random order of the map.
func lockOrder(totals map[string]counters) []string {
	rights := make([]string, 0, len(totals))
	for right := range totals {
		rights = append(rights, right)
	}
	slices.SortFunc(rights, strings.Compare)
	return rights
}

// sameAsStored checks that a batch already stored came again unchanged.
func sameAsStored(ctx context.Context, tx pgx.Tx, nodeID string, b Batch) error {
	var stored Batch
	err := tx.QueryRow(ctx, `SELECT seq, counter_epoch, engine_run, entitlement_id, kind, up, down, cum_up, cum_down
		FROM mimas.usage_batches WHERE node_id = $1 AND seq = $2`, nodeID, b.Seq).
		Scan(&stored.Seq, &stored.CounterEpoch, &stored.EngineRun, &stored.EntitlementID, &stored.Kind,
			&stored.Up, &stored.Down, &stored.CumUp, &stored.CumDown)
	if err != nil {
		return err
	}
	if stored != b {
		return fmt.Errorf("%w: seq %d", ErrConflict, b.Seq)
	}
	return nil
}

// Usage is the confirmed usage of a right; Uncertain marks an unknown tail.
type Usage struct {
	Up        int64 `json:"up"`
	Down      int64 `json:"down"`
	Uncertain bool  `json:"uncertain"`
}

// Of returns the usage of a right (zero if nothing was reported).
func (s *Store) Of(ctx context.Context, entitlementID string) (Usage, error) {
	var u Usage
	if !uuidPattern.MatchString(entitlementID) {
		return u, fmt.Errorf("%w: entitlement_id", ErrInvalid)
	}
	err := s.pool.QueryRow(ctx, `SELECT up, down, uncertain FROM mimas.quota_ledger WHERE entitlement_id = $1`, entitlementID).
		Scan(&u.Up, &u.Down, &u.Uncertain)
	if errors.Is(err, pgx.ErrNoRows) {
		return Usage{}, nil
	}
	return u, err
}

// Acked returns the highest contiguous batch stored for a node.
func (s *Store) Acked(ctx context.Context, nodeID string) (int64, error) {
	var acked int64
	err := s.pool.QueryRow(ctx, `SELECT acked_seq FROM mimas.usage_progress WHERE node_id = $1`, nodeID).Scan(&acked)
	if errors.Is(err, pgx.ErrNoRows) {
		return 0, nil
	}
	return acked, err
}

// Usage states for reading (Codex upstream review 2026-11-30, §8.1).
const (
	// StateNoReports: no node serving the right has delivered usage yet,
	// and nothing is counted.
	StateNoReports = "no_reports"
	// StateConfirmed: every node serving the right delivered within
	// StaleAfter; zero bytes is a confirmed zero.
	StateConfirmed = "confirmed"
	// StateStale: some node serving the right has not delivered within
	// StaleAfter (or never); its usage since then is not known yet.
	StateStale = "stale"
	// StateUncertain: a lost record left a tail whose bytes are unknown.
	StateUncertain = "uncertain"
)

// DefaultStaleAfter is how long a node may stay without a delivery after a
// successful reading of its counters (an empty one counts, a heartbeat does
// not) before its data is called stale. A mark for display only (ADR-0021
// У1): quotas, usage, leases and the node's online state do not depend on it.
const DefaultStaleAfter = 10 * time.Minute

// Report is the usage of a right as read by the external panel: the
// confirmed bytes and how far they can be trusted.
type Report struct {
	Usage
	State        string     `json:"state"`
	LastReportAt *time.Time `json:"last_report_at"` // the latest delivery of a node serving the right
	StaleNodes   []string   `json:"stale_nodes"`    // nodes serving the right without a fresh delivery
}

// Report reads the usage of a right and its state. It only reads; the
// ledger is not changed.
func (s *Store) Report(ctx context.Context, entitlementID string) (Report, error) {
	u, err := s.Of(ctx, entitlementID)
	if err != nil {
		return Report{}, err
	}
	r := Report{Usage: u, StaleNodes: []string{}}
	var counted bool
	if err := s.pool.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM mimas.quota_ledger WHERE entitlement_id = $1)`, entitlementID).
		Scan(&counted); err != nil {
		return Report{}, err
	}
	// The nodes whose Access State grants the right, and their last delivery.
	rows, err := s.pool.Query(ctx, `SELECT DISTINCT i.node_id, p.collected_at, p.collected_at > now() - $2::interval
		FROM mimas.access_entries a JOIN mimas.engine_instances i ON i.id = a.engine_instance_id
		LEFT JOIN mimas.usage_progress p ON p.node_id = i.node_id
		WHERE a.entitlement_id = $1 AND a.entry IS NOT NULL ORDER BY i.node_id`,
		entitlementID, fmt.Sprintf("%d milliseconds", s.StaleAfter.Milliseconds()))
	if err != nil {
		return Report{}, err
	}
	delivered := false
	var node string
	var last *time.Time
	var fresh *bool
	if _, err := pgx.ForEachRow(rows, []any{&node, &last, &fresh}, func() error {
		if last != nil {
			delivered = true
			if r.LastReportAt == nil || last.After(*r.LastReportAt) {
				t := last.UTC()
				r.LastReportAt = &t
			}
		}
		if fresh == nil || !*fresh {
			r.StaleNodes = append(r.StaleNodes, node)
		}
		return nil
	}); err != nil {
		return Report{}, err
	}
	switch {
	case u.Uncertain:
		r.State = StateUncertain
	case !counted && !delivered:
		r.State = StateNoReports
	case len(r.StaleNodes) > 0:
		r.State = StateStale
	default:
		r.State = StateConfirmed
	}
	return r, nil
}
