package alerts

import (
	"context"
	"encoding/hex"
	"encoding/json"
	"errors"
	"reflect"

	"github.com/jackc/pgx/v5/pgconn"
)

// BackupDeliveryReason is a terminal, public attention condition from
// ADR-0029, not a transport error, attempt number or delivery chronology.
type BackupDeliveryReason string

const (
	BackupDeliveryConfiguration  BackupDeliveryReason = "configuration"
	BackupDeliveryRetryExhausted BackupDeliveryReason = "retry_exhausted"
	BackupDeliveryMetadataOnly   BackupDeliveryReason = "metadata_only"
)

// BackupDeliveryExecutor is the one database operation used by this adapter.
// A pgx.Tx implements it. The caller owns this database transaction. When
// delivery outcomes live in a separate store (such as the local queue ledger),
// reconcile those durable outcomes idempotently and retry failed alert writes;
// an alert write failure must not roll back or replay a file transfer.
// This interface is narrow so local tests need no database or network.
type BackupDeliveryExecutor interface {
	Exec(context.Context, string, ...any) (pgconn.CommandTag, error)
}

// ErrBackupDeliveryStore never wraps the executor's error: arbitrary database
// diagnostics must not reach logs, audit records or API responses via this
// delivery boundary.
var ErrBackupDeliveryStore = errors.New("backup delivery attention record could not be stored")

// RaiseBackupDelivery records at most one alert row for a ciphertext SHA-256.
// The caller must obtain ciphertextSHA256 from verified PreparedDelivery
// metadata; syntax validation here does not establish the file's integrity or
// provenance. The adapter deliberately accepts no token, chat ID, path, raw
// error, unbounded detail map, or transport response.
//
// A previously unseen reason is merged into the row, increments occurrences,
// and reopens it as the existing catalog does for a new occurrence. Repeating
// any previously recorded reason (including A, B, A) is a complete no-op and
// does not reopen an acknowledgement. Thus occurrences counts distinct
// conditions (at most three), never retries. Details.reason is the most
// recently newly observed condition, not delivery progress or a chronology;
// reason_* flags retain all observed conditions. Their arrival order has no
// semantic significance. Acknowledgement/resolve remain caller-managed.
//
// No running application calls this adapter yet; a future integration must
// derive the terminal reason from the delivery state rather than raw errors.
func RaiseBackupDelivery(ctx context.Context, tx BackupDeliveryExecutor, ciphertextSHA256 string, reason BackupDeliveryReason) error {
	if ctx == nil || backupDeliveryExecutorIsNil(tx) || !canonicalBackupSHA256(ciphertextSHA256) {
		return ErrInvalid
	}
	switch reason {
	case BackupDeliveryConfiguration, BackupDeliveryRetryExhausted, BackupDeliveryMetadataOnly:
	default:
		return ErrInvalid
	}
	if err := ctx.Err(); err != nil {
		if errors.Is(err, context.DeadlineExceeded) {
			return context.DeadlineExceeded
		}
		return context.Canceled
	}
	// String flags match Entry.Details' map[string]string schema. No value is
	// derived from a remote server or an arbitrary user-provided description.
	details, _ := json.Marshal(map[string]string{
		"reason": string(reason), "reason_" + string(reason): "true",
	})
	_, err := tx.Exec(ctx, `INSERT INTO mimas.alerts AS a (code, severity, resource_kind, resource_id, details)
		VALUES ($1, $2, $3, $4, $5::jsonb)
		ON CONFLICT (code, resource_kind, resource_id) DO UPDATE SET
			state = 'open', severity = EXCLUDED.severity,
			last_seen_at = greatest(clock_timestamp(), a.last_seen_at),
			occurrences = a.occurrences + 1, details = a.details || EXCLUDED.details,
			acknowledged_by = NULL, acknowledged_at = NULL
		WHERE NOT (a.details @> (EXCLUDED.details - 'reason'))`,
		CodeBackupDelivery, catalog[CodeBackupDelivery].severity, "backup_ciphertext", ciphertextSHA256, string(details))
	if err != nil {
		return ErrBackupDeliveryStore
	}
	return nil
}

func canonicalBackupSHA256(value string) bool {
	if len(value) != 64 {
		return false
	}
	digest, err := hex.DecodeString(value)
	return err == nil && hex.EncodeToString(digest) == value
}

func backupDeliveryExecutorIsNil(tx BackupDeliveryExecutor) bool {
	if tx == nil {
		return true
	}
	value := reflect.ValueOf(tx)
	switch value.Kind() {
	case reflect.Chan, reflect.Func, reflect.Interface, reflect.Map, reflect.Pointer, reflect.Slice:
		return value.IsNil()
	}
	return false
}
