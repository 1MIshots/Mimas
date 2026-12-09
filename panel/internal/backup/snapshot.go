package backup

import (
	"context"
	"errors"
	"time"

	panelcrypto "github.com/1mishots/mimas/panel/internal/crypto"
	"github.com/1mishots/mimas/panel/internal/schema"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

const snapshotSchemaVersion = `SELECT coalesce(max(version_id),0) FROM public.goose_db_version WHERE is_applied`

var ErrSnapshot = errors.New("cannot obtain a consistent backup snapshot; check schema owner, versions and key registry")

// WithSnapshot exports one repeatable-read, read-only snapshot for pg_dump
// and its manifest. The exporter stays open until dump returns. Key
// validation uses the SAME snapshot and never initializes or rotates keys.
func WithSnapshot(ctx context.Context, pool *pgxpool.Pool, key panelcrypto.Key, panelVersion string, dump func(string, Manifest) error) error {
	tx, err := pool.BeginTx(ctx, pgx.TxOptions{IsoLevel: pgx.RepeatableRead, AccessMode: pgx.ReadOnly})
	if err != nil {
		return ErrSnapshot
	}
	defer func() {
		cleanup, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = tx.Rollback(cleanup)
	}()
	var owner bool
	var current, server int64
	m := Manifest{FormatVersion: FormatVersion, PanelVersion: panelVersion, Nodes: []NodeMark{}, AccessStates: []AccessMark{}}
	err = tx.QueryRow(ctx, `SELECT n.nspowner = (SELECT oid FROM pg_roles WHERE rolname=current_user),
		current_setting('server_version_num')::bigint, current_setting('server_version'), transaction_timestamp()
		FROM pg_namespace n WHERE n.nspname='mimas'`).Scan(&owner, &server, &m.PostgreSQLVersion, &m.CreatedAt)
	if err != nil || !owner || server/10000 != 18 {
		return ErrSnapshot
	}
	expected, err := schema.ExpectedVersion()
	if err != nil {
		return ErrSnapshot
	}
	if err := tx.QueryRow(ctx, snapshotSchemaVersion).Scan(&current); err != nil || current != expected {
		return ErrSnapshot
	}
	m.SchemaVersion = current
	if err := panelcrypto.ValidateBackupKey(ctx, tx, key); err != nil {
		return ErrSnapshot
	}
	if err := loadSnapshotMarks(ctx, tx, &m); err != nil {
		return ErrSnapshot
	}
	m.CreatedAt = m.CreatedAt.UTC()
	var id string
	if err := tx.QueryRow(ctx, `SELECT pg_export_snapshot()`).Scan(&id); err != nil || id == "" {
		return ErrSnapshot
	}
	return dump(id, m)
}

func loadSnapshotMarks(ctx context.Context, tx pgx.Tx, m *Manifest) error {
	// The restore of the panel this copy belongs to (ADR-0024 п. 2).
	if err := tx.QueryRow(ctx, `SELECT restore_id::text FROM mimas.installation`).Scan(&m.RestoreID); err != nil {
		return ErrSnapshot
	}
	if err := tx.QueryRow(ctx, `SELECT epoch FROM mimas.control_epoch WHERE singleton`).Scan(&m.ControlEpoch); err != nil {
		return ErrSnapshot
	}
	if err := tx.QueryRow(ctx, `SELECT coalesce(max(change_seq),0) FROM mimas.entitlements`).Scan(&m.ChangeHighWater); err != nil {
		return ErrSnapshot
	}
	rows, err := tx.Query(ctx, `SELECT n.id::text, n.control_epoch, n.command_seq,
		coalesce(u.acked_seq,0), coalesce(u.counter_epoch,0), coalesce(u.collected_id,0)
		FROM mimas.nodes n LEFT JOIN mimas.usage_progress u ON u.node_id=n.id ORDER BY n.id LIMIT 1025`)
	if err != nil {
		return ErrSnapshot
	}
	for rows.Next() {
		var n NodeMark
		if err := rows.Scan(&n.NodeID, &n.ControlEpoch, &n.CommandHighWater, &n.UsageAckedSeq, &n.UsageCounterEpoch, &n.UsageCollectionID); err != nil {
			rows.Close()
			return ErrSnapshot
		}
		m.Nodes = append(m.Nodes, n)
	}
	err = rows.Err()
	rows.Close()
	if err != nil || len(m.Nodes) > 1024 {
		return ErrSnapshot
	}
	rows, err = tx.Query(ctx, `SELECT engine_instance_id::text,seq,applied_seq FROM mimas.access_states ORDER BY engine_instance_id LIMIT 1025`)
	if err != nil {
		return ErrSnapshot
	}
	for rows.Next() {
		var a AccessMark
		if err := rows.Scan(&a.EngineInstanceID, &a.Version, &a.AppliedVersion); err != nil {
			rows.Close()
			return ErrSnapshot
		}
		m.AccessStates = append(m.AccessStates, a)
	}
	err = rows.Err()
	rows.Close()
	if err != nil || len(m.AccessStates) > 1024 {
		return ErrSnapshot
	}
	return nil
}
