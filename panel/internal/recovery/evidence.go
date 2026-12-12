package recovery

import (
	"context"
	"errors"
	"fmt"
	"regexp"
	"time"

	"github.com/jackc/pgx/v5"

	"github.com/1mishots/mimas/panel/internal/audit"
)

// MaxInstances bounds the engine instances in one node's evidence.
const MaxInstances = 16

// MaxCounter bounds every counter in a node's evidence: the panel raises
// its own counters to them (A2 step 9д-2) and must still count on.
const MaxCounter = int64(1) << 62

// MaxReportNodes bounds the nodes listed in a report.
const MaxReportNodes = 1024

// ErrEvidence refuses malformed evidence.
var ErrEvidence = errors.New("malformed node evidence")

var (
	instanceName = regexp.MustCompile(`^[a-z0-9][a-z0-9_-]{0,31}$`)
	stateHash    = regexp.MustCompile(`^[0-9a-f]{64}$`)
)

// Evidence is what a node reports in hello (ADR-0024 п. 3, п. 5): the last
// command number it knows, its last usage batch and the confirmed Access
// State of each engine instance. Its control epoch comes with hello itself.
type Evidence struct {
	CommandSeq        int64 `json:"command_seq"`
	UsageCounterEpoch int64 `json:"usage_counter_epoch"`
	UsageSeq          int64 `json:"usage_seq"`
	// UsageAcked: every batch up to it was acknowledged and dropped by the
	// node; the node can no longer send them (A2 step 9д-2б).
	UsageAcked   int64            `json:"usage_acked_seq"`
	AccessStates []AccessEvidence `json:"access_states"`
}

// AccessEvidence is the Access State version and hash an engine instance of
// the node confirmed; version 0 means none yet.
type AccessEvidence struct {
	Instance string `json:"instance"`
	Version  int64  `json:"version"`
	Hash     string `json:"hash,omitempty"`
}

// Validate checks the form of the evidence.
func (e Evidence) Validate() error {
	if e.CommandSeq < 0 || e.UsageCounterEpoch < 0 || e.UsageSeq < 0 {
		return fmt.Errorf("%w: counters must not be negative", ErrEvidence)
	}
	if e.CommandSeq > MaxCounter || e.UsageCounterEpoch > MaxCounter || e.UsageSeq > MaxCounter {
		return fmt.Errorf("%w: counters must not exceed %d", ErrEvidence, MaxCounter)
	}
	if e.UsageAcked < 0 || e.UsageAcked > e.UsageSeq {
		return fmt.Errorf("%w: the dropped usage batches must be 0 up to the last batch", ErrEvidence)
	}
	if len(e.AccessStates) > MaxInstances {
		return fmt.Errorf("%w: at most %d engine instances", ErrEvidence, MaxInstances)
	}
	seen := map[string]bool{}
	for _, a := range e.AccessStates {
		switch {
		case !instanceName.MatchString(a.Instance) || seen[a.Instance]:
			return fmt.Errorf("%w: engine instance names must be distinct lower-case names", ErrEvidence)
		case a.Version < 0 || a.Version > MaxCounter:
			return fmt.Errorf("%w: an Access State version must be 0-%d", ErrEvidence, MaxCounter)
		case a.Version == 0 && a.Hash != "":
			return fmt.Errorf("%w: version 0 has no hash", ErrEvidence)
		case a.Version > 0 && !stateHash.MatchString(a.Hash):
			return fmt.Errorf("%w: a confirmed version has a hash of 64 lower-case hex digits", ErrEvidence)
		}
		seen[a.Instance] = true
	}
	return nil
}

// RecordEvidence records a node's evidence in tx while the panel is in
// recovery mode, or for a still isolated node returning at the new
// epoch after exit. For each value the highest one the node reported for this
// restore is kept: a node that later reports less (an older disk) does not
// lower what is known. Evidence of another restore is dropped first.
func RecordEvidence(ctx context.Context, tx pgx.Tx, nodeID string, epoch int64, e Evidence) error {
	if epoch < 1 {
		return fmt.Errorf("%w: the control epoch must be positive", ErrEvidence)
	}
	if err := e.Validate(); err != nil {
		return err
	}
	var restore string
	err := tx.QueryRow(ctx, `SELECT restore_id::text FROM mimas.recovery_mode`).Scan(&restore)
	if errors.Is(err, pgx.ErrNoRows) {
		err = tx.QueryRow(ctx, `SELECT pending_restore::text FROM mimas.nodes n
			JOIN mimas.control_epoch c ON c.epoch = n.control_epoch
			WHERE n.id = $1 AND c.epoch = $2 AND pending_restore IS NOT NULL`, nodeID, epoch).Scan(&restore)
	}
	if errors.Is(err, pgx.ErrNoRows) {
		return nil
	}
	if err != nil {
		return err
	}
	if _, err := tx.Exec(ctx, `DELETE FROM mimas.node_evidence WHERE node_id = $1 AND restore_id <> $2`, nodeID, restore); err != nil {
		return err
	}
	// The usage counters compare as a pair: a new counter epoch numbers its
	// batches from zero again.
	if _, err := tx.Exec(ctx, `INSERT INTO mimas.node_evidence AS n
		(node_id, restore_id, control_epoch, command_seq, usage_counter_epoch, usage_seq)
		VALUES ($1, $2, $3, $4, $5, $6)
		ON CONFLICT (node_id) DO UPDATE SET
			control_epoch = GREATEST(n.control_epoch, excluded.control_epoch),
			command_seq = GREATEST(n.command_seq, excluded.command_seq),
			usage_counter_epoch = CASE WHEN (excluded.usage_counter_epoch, excluded.usage_seq) > (n.usage_counter_epoch, n.usage_seq)
				THEN excluded.usage_counter_epoch ELSE n.usage_counter_epoch END,
			usage_seq = CASE WHEN (excluded.usage_counter_epoch, excluded.usage_seq) > (n.usage_counter_epoch, n.usage_seq)
				THEN excluded.usage_seq ELSE n.usage_seq END,
			reported_at = clock_timestamp()`,
		nodeID, restore, epoch, e.CommandSeq, e.UsageCounterEpoch, e.UsageSeq); err != nil {
		return err
	}
	// The panel's command counter rises above the node's highest number
	// (ADR-0024 п. 5, A2 step 9д-2а): the copy numbers from an older
	// counter, and the node takes a number it has run as a replay. The
	// counter never falls.
	if _, err := tx.Exec(ctx, `UPDATE mimas.nodes SET command_seq = $2 WHERE id = $1 AND command_seq < $2`,
		nodeID, e.CommandSeq); err != nil {
		return err
	}
	for _, a := range e.AccessStates {
		var h *string
		if a.Version > 0 {
			h = &a.Hash
		}
		if _, err := tx.Exec(ctx, `INSERT INTO mimas.node_evidence_access AS a (node_id, restore_id, instance, version, hash)
			VALUES ($1, $2, $3, $4, $5)
			ON CONFLICT (node_id, instance) DO UPDATE SET version = excluded.version, hash = excluded.hash
			WHERE excluded.version > a.version`, nodeID, restore, a.Instance, a.Version, h); err != nil {
			return err
		}
	}
	if err := renumberAccess(ctx, tx, nodeID, e); err != nil {
		return err
	}
	return skipDroppedUsage(ctx, tx, nodeID, e)
}

// renumberAccess: an engine instance of the node holds a newer Access State
// than the copy, or another set at the copy's version (ADR-0024 п. 5, A2
// step 9д-2в). The panel numbers its own set above the node's version and
// keeps no delta before it: after recovery mode the node gets the panel's
// set as a snapshot, never deltas from a version the two do not share, and
// confirms it by its hash. The node's instances are locked in the order
// accessstate.Changed locks them.
func renumberAccess(ctx context.Context, tx pgx.Tx, nodeID string, e Evidence) error {
	reported := map[string]AccessEvidence{}
	for _, a := range e.AccessStates {
		reported[a.Instance] = a
	}
	if len(reported) == 0 {
		return nil
	}
	type instance struct {
		id, name, hash string
		seq            int64
		unpulled       bool
	}
	rows, err := tx.Query(ctx, `SELECT s.engine_instance_id::text, i.name, s.hash, s.seq, s.recovery_snapshot IS NOT DISTINCT FROM 0 FROM mimas.access_states s
		JOIN mimas.engine_instances i ON i.id = s.engine_instance_id WHERE i.node_id = $1
		ORDER BY s.engine_instance_id FOR UPDATE OF s`, nodeID)
	if err != nil {
		return err
	}
	instances, err := pgx.CollectRows(rows, func(row pgx.CollectableRow) (instance, error) {
		var i instance
		return i, row.Scan(&i.id, &i.name, &i.hash, &i.seq, &i.unpulled)
	})
	if err != nil {
		return err
	}
	for _, i := range instances {
		a, ok := reported[i.name]
		// A late node can already hold the number prepared at exit.
		// Before its first pull it needs a strictly newer snapshot too.
		if !ok || a.Version < i.seq || (a.Version == i.seq && a.Hash == i.hash && !i.unpulled) {
			continue
		}
		to := a.Version + 1
		if _, err := tx.Exec(ctx, `UPDATE mimas.access_states SET seq = $2, base_seq = $2, base_hash = hash
			WHERE engine_instance_id = $1`, i.id, to); err != nil {
			return err
		}
		if _, err := tx.Exec(ctx, `DELETE FROM mimas.access_deltas WHERE engine_instance_id = $1`, i.id); err != nil {
			return err
		}
		if err := audit.Record(ctx, tx, audit.Event{Action: "access.renumbered_after_restore", TargetKind: "node", TargetID: nodeID,
			Details: map[string]any{"instance": i.name, "from_seq": i.seq, "node_seq": a.Version, "to_seq": to},
			Actor:   &audit.Actor{Kind: audit.ActorNode, ID: nodeID}}); err != nil {
			return err
		}
	}
	return nil
}

// skipDroppedUsage: the node dropped its usage batches up to UsageAcked
// after the old panel acknowledged them (ADR-0024 п. 5, A2 step 9д-2б).
// When the copy acknowledged fewer, those batches can never come again:
// the panel skips them, marks every right the node serves uncertain (their
// bytes are unknown, never free) and lets each counter chain of the node's
// current counter epochs take its next reading as its new base once
// (usage.Store.IngestCollected). One delivery of a node at a time: the
// progress row is locked as in a delivery.
func skipDroppedUsage(ctx context.Context, tx pgx.Tx, nodeID string, e Evidence) error {
	if e.UsageAcked < 1 {
		return nil
	}
	if _, err := tx.Exec(ctx, `INSERT INTO mimas.usage_progress (node_id) VALUES ($1) ON CONFLICT (node_id) DO NOTHING`, nodeID); err != nil {
		return err
	}
	var acked int64
	if err := tx.QueryRow(ctx, `SELECT acked_seq FROM mimas.usage_progress WHERE node_id = $1 FOR UPDATE`, nodeID).Scan(&acked); err != nil {
		return err
	}
	if acked >= e.UsageAcked {
		return nil // the panel holds every batch the node dropped
	}
	if _, err := tx.Exec(ctx, `UPDATE mimas.usage_progress SET acked_seq = $2, rebase_seq = $2, rebase_epoch = $3, updated_at = now()
		WHERE node_id = $1`, nodeID, e.UsageAcked, e.UsageCounterEpoch); err != nil {
		return err
	}
	// The ledger rows in one order, as a delivery locks them.
	if _, err := tx.Exec(ctx, `INSERT INTO mimas.quota_ledger (entitlement_id, uncertain)
		SELECT DISTINCT a.entitlement_id, true FROM mimas.access_entries a
			JOIN mimas.engine_instances i ON i.id = a.engine_instance_id WHERE i.node_id = $1 ORDER BY 1
		ON CONFLICT (entitlement_id) DO UPDATE SET uncertain = true, updated_at = now()`, nodeID); err != nil {
		return err
	}
	return audit.Record(ctx, tx, audit.Event{Action: "usage.skipped_after_restore", TargetKind: "node", TargetID: nodeID,
		Details: map[string]any{"from_seq": acked + 1, "to_seq": e.UsageAcked}, Actor: &audit.Actor{Kind: audit.ActorNode, ID: nodeID}})
}

// Reader is a pool or a transaction that runs queries.
type Reader interface {
	Querier
	Query(ctx context.Context, sql string, args ...any) (pgx.Rows, error)
}

// Report is the evidence collected for the current restore, shown to the
// administrator before the EpochAdvance is signed (ADR-0024 п. 4, п. 8).
type Report struct {
	Checks    *Checks `json:"checks,omitempty"`
	RestoreID string  `json:"restore_id"`
	// PanelEpoch is the panel's control epoch (the copy's until an
	// EpochAdvance is accepted); MaxEpoch the highest of it and every epoch a
	// node reported. A new epoch must be above MaxEpoch.
	PanelEpoch int64          `json:"panel_epoch"`
	MaxEpoch   int64          `json:"max_epoch"`
	Total      int            `json:"nodes_total"`
	Reported   int            `json:"nodes_reported"`
	Nodes      []NodeEvidence `json:"nodes"`
}

// NodeEvidence is one node of the report; Evidence is nil for a node that
// has not reported in this restore.
type NodeEvidence struct {
	Reconciled bool              `json:"reconciled"`
	NodeID     string            `json:"node_id"`
	Name       string            `json:"name"`
	Evidence   *ReportedEvidence `json:"evidence"`
	// Unreachable is the node's declaration in this restore (A2 step 9ж), nil
	// when it was not declared unreachable.
	Unreachable *Unreachable `json:"unreachable"`
}

// ReportedEvidence is the highest evidence a node reported.
type ReportedEvidence struct {
	ControlEpoch int64 `json:"control_epoch"`
	Evidence
	ReportedAt time.Time `json:"reported_at"`
}

// EvidenceReport returns the evidence of the current restore, or nil
// outside recovery mode. At most MaxReportNodes nodes are listed; the
// counts and the maximum epoch cover all of them.
func EvidenceReport(ctx context.Context, q Reader) (*Report, error) {
	mark, err := Current(ctx, q)
	if err != nil || mark == nil {
		return nil, err
	}
	r := &Report{RestoreID: mark.RestoreID, Nodes: []NodeEvidence{}}
	if err := q.QueryRow(ctx, `SELECT e.epoch, GREATEST(e.epoch, coalesce(max(v.control_epoch), 0)),
		(SELECT count(*) FROM mimas.nodes), count(v.node_id)
		FROM mimas.control_epoch e LEFT JOIN mimas.node_evidence v ON v.restore_id = $1
		GROUP BY e.epoch`, mark.RestoreID).Scan(&r.PanelEpoch, &r.MaxEpoch, &r.Total, &r.Reported); err != nil {
		return nil, err
	}
	rows, err := q.Query(ctx, `SELECT n.id::text, n.name, v.control_epoch, v.command_seq, v.usage_counter_epoch, v.usage_seq, v.reported_at,
			u.reason, u.declared_by::text, u.declared_at, u.leases_until, u.uncertain_rights,
			($3 AND mimas.recovery_node_ready($1, n.id))
		FROM mimas.nodes n LEFT JOIN mimas.node_evidence v ON v.node_id = n.id AND v.restore_id = $1
			LEFT JOIN mimas.unreachable_nodes u ON u.node_id = n.id AND u.restore_id = $1
		ORDER BY n.name LIMIT $2`, mark.RestoreID, MaxReportNodes, mark.Phase == 2)
	if err != nil {
		return nil, err
	}
	index := map[string]*ReportedEvidence{}
	for rows.Next() {
		var n NodeEvidence
		var epoch, command, usageEpoch, usageSeq *int64
		var at, declaredAt, leasesUntil *time.Time
		var reason, declaredBy *string
		var uncertain *int
		if err := rows.Scan(&n.NodeID, &n.Name, &epoch, &command, &usageEpoch, &usageSeq, &at,
			&reason, &declaredBy, &declaredAt, &leasesUntil, &uncertain, &n.Reconciled); err != nil {
			rows.Close()
			return nil, err
		}
		if reason != nil {
			n.Unreachable = &Unreachable{Reason: *reason, DeclaredBy: *declaredBy, DeclaredAt: declaredAt.UTC(), UncertainRights: *uncertain}
			if leasesUntil != nil {
				t := leasesUntil.UTC()
				n.Unreachable.LeasesUntil = &t
			}
		}
		if epoch != nil {
			n.Evidence = &ReportedEvidence{ControlEpoch: *epoch, ReportedAt: at.UTC(),
				Evidence: Evidence{CommandSeq: *command, UsageCounterEpoch: *usageEpoch, UsageSeq: *usageSeq, AccessStates: []AccessEvidence{}}}
			index[n.NodeID] = n.Evidence
		}
		r.Nodes = append(r.Nodes, n)
	}
	rows.Close()
	if err := rows.Err(); err != nil {
		return nil, err
	}
	access, err := q.Query(ctx, `SELECT node_id::text, instance, version, coalesce(hash, '') FROM mimas.node_evidence_access
		WHERE restore_id = $1 ORDER BY node_id, instance`, mark.RestoreID)
	if err != nil {
		return nil, err
	}
	defer access.Close()
	for access.Next() {
		var node string
		var a AccessEvidence
		if err := access.Scan(&node, &a.Instance, &a.Version, &a.Hash); err != nil {
			return nil, err
		}
		if e := index[node]; e != nil {
			e.AccessStates = append(e.AccessStates, a)
		}
	}
	return r, access.Err()
}
