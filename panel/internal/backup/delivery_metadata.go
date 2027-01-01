package backup

import (
	"context"
	"errors"
	"fmt"
	"io"
	"math"

	tokencrypto "github.com/1mishots/mimas/panel/internal/crypto"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgtype"
	"github.com/jackc/pgx/v5/pgxpool"
)

var (
	ErrDeliveryMetadataInvalid     = errors.New("backup delivery metadata input is invalid")
	ErrDeliveryMetadataUnavailable = errors.New("backup delivery metadata is unavailable")
	ErrDeliveryMetadataConflict    = errors.New("backup delivery metadata or credential changed")
)

// DeliveryMetadataSnapshot is a consistent committed metadata read, NOT an
// activation/send grant. TokenCurrent reports whether the saved EXACT reference
// matched the vault in this statement's snapshot. A subsequent rotation may
// invalidate it. Read also returns stale metadata, unchanged, so its independent
// Revision can be used to repair/clear it with CAS. Use Loader, not Read, with a
// DeliveryRestoreBoundary. Nothing here resolves a token or persists activation.
type DeliveryMetadataSnapshot struct {
	Revision     int64
	Configured   bool
	TokenCurrent bool
	Metadata     DeliveryRestoreMetadata
}

func (DeliveryMetadataSnapshot) Format(s fmt.State, _ rune) {
	_, _ = io.WriteString(s, "[backup delivery metadata snapshot redacted]")
}

type deliveryMetadataDB interface {
	QueryRow(context.Context, string, ...any) pgx.Row
}

// DeliveryMetadataStore persists one nonsensitive chat/exact-ref tuple. Only
// the trusted settings owner may write. It must revoke settings and suspend its
// queue BEFORE changing chat/credentials, then reload via the restore boundary.
// This store does not authorize requests or coordinate token rotation: vault
// writes remain separate transactions. No claim of atomic token+settings write
// or revocation of a previously loaded in-memory pair is made. All writes for a
// lifecycle owner must remain under that owner's coordination; no route/worker
// is registered here. Existing in-flight due batches may finish while Disable
// waits. CAS prevents lost metadata updates, not replay across full DB restore.
type DeliveryMetadataStore struct{ db deliveryMetadataDB }

func (*DeliveryMetadataStore) Format(s fmt.State, _ rune) {
	_, _ = io.WriteString(s, "[backup delivery metadata store redacted]")
}

func NewDeliveryMetadataStore(pool *pgxpool.Pool) (*DeliveryMetadataStore, error) {
	if pool == nil {
		return nil, ErrDeliveryMetadataInvalid
	}
	return &DeliveryMetadataStore{db: pool}, nil
}

func (s *DeliveryMetadataStore) ready(ctx context.Context) error {
	if ctx == nil {
		return ErrDeliveryMetadataInvalid
	}
	if s == nil || s.db == nil {
		return ErrDeliveryMetadataUnavailable
	}
	return ctx.Err()
}

func metadataFailure(ctx context.Context, fallback error) error {
	if ctx.Err() != nil {
		return ctx.Err()
	}
	return fallback
}

// Read reads the tuple, metadata revision, and exact vault match in one SQL
// statement. Missing/corrupt control rows fail closed. An unconfigured row is
// valid for CAS but cannot be loaded as settings. No plaintext/envelope is read.
func (s *DeliveryMetadataStore) Read(ctx context.Context) (DeliveryMetadataSnapshot, error) {
	if err := s.ready(ctx); err != nil {
		return DeliveryMetadataSnapshot{}, err
	}
	var result DeliveryMetadataSnapshot
	var chat, revision pgtype.Int8
	var id pgtype.Text
	err := s.db.QueryRow(ctx, `SELECT m.revision, m.chat_id, m.token_id::text, m.token_revision,
		t.id IS NOT NULL FROM mimas.backup_telegram_metadata m
		LEFT JOIN mimas.backup_telegram_tokens t ON t.id=m.token_id AND t.revision=m.token_revision
		WHERE m.singleton`).Scan(&result.Revision, &chat, &id, &revision, &result.TokenCurrent)
	if err != nil || result.Revision < 0 {
		return DeliveryMetadataSnapshot{}, metadataFailure(ctx, ErrDeliveryMetadataUnavailable)
	}
	if err := ctx.Err(); err != nil {
		return DeliveryMetadataSnapshot{}, err
	}
	if !chat.Valid && !id.Valid && !revision.Valid && !result.TokenCurrent {
		return result, nil
	}
	ref := tokencrypto.TelegramTokenRef{ID: id.String, Revision: revision.Int64}
	if !chat.Valid || !id.Valid || !revision.Valid || chat.Int64 <= 0 || !validDeliverySettingsRef(ref) || result.Revision == 0 {
		return DeliveryMetadataSnapshot{}, ErrDeliveryMetadataUnavailable
	}
	result.Configured = true
	result.Metadata = DeliveryRestoreMetadata{ChatID: chat.Int64, TokenRef: ref}
	return result, nil
}

// Loader is a DeliveryRestoreLoader. Unconfigured or stale references are not
// upgraded/replaced with the current vault ref. The boundary creates a fresh
// disabled marker, never an old activation or resumed queue.
func (s *DeliveryMetadataStore) Loader(ctx context.Context) (DeliveryRestoreMetadata, error) {
	value, err := s.Read(ctx)
	if err != nil {
		return DeliveryRestoreMetadata{}, err
	}
	if !value.Configured || !value.TokenCurrent {
		return DeliveryRestoreMetadata{}, ErrDeliveryMetadataUnavailable
	}
	return value.Metadata, nil
}

// Set atomically CAS-updates the entire metadata tuple, only if the requested
// exact vault reference exists in the same statement snapshot. Its match can
// become stale immediately after a separate rotation; it is not a token write.
// A conflict covers both stale metadata revision and missing/stale vault ref.
// A connection error can leave commit outcome unknown: read state, never infer
// rollback or retry a credential write from this error.
func (s *DeliveryMetadataStore) Set(ctx context.Context, expectedRevision int64, metadata DeliveryRestoreMetadata) (DeliveryMetadataSnapshot, error) {
	if err := s.ready(ctx); err != nil {
		return DeliveryMetadataSnapshot{}, err
	}
	if expectedRevision < 0 || expectedRevision == math.MaxInt64 || metadata.ChatID <= 0 || !validDeliverySettingsRef(metadata.TokenRef) {
		return DeliveryMetadataSnapshot{}, ErrDeliveryMetadataInvalid
	}
	var revision int64
	err := s.db.QueryRow(ctx, `UPDATE mimas.backup_telegram_metadata SET revision=revision+1,
		chat_id=$2, token_id=$3, token_revision=$4 WHERE singleton AND revision=$1
		AND EXISTS (SELECT 1 FROM mimas.backup_telegram_tokens WHERE id=$3 AND revision=$4)
		RETURNING revision`, expectedRevision, metadata.ChatID, metadata.TokenRef.ID, metadata.TokenRef.Revision).Scan(&revision)
	if err != nil {
		return DeliveryMetadataSnapshot{}, metadataWriteError(ctx, err)
	}
	if err := ctx.Err(); err != nil {
		return DeliveryMetadataSnapshot{}, err
	}
	if revision != expectedRevision+1 {
		return DeliveryMetadataSnapshot{}, ErrDeliveryMetadataUnavailable
	}
	return DeliveryMetadataSnapshot{Revision: revision, Configured: true, TokenCurrent: true, Metadata: metadata}, nil
}

// Clear removes the tuple without deleting/recreating the singleton or resetting
// its CAS revision. It cannot revoke an in-memory pair; the owner must do so
// first. It works even when the saved token ref is stale or no longer exists.
func (s *DeliveryMetadataStore) Clear(ctx context.Context, expectedRevision int64) (DeliveryMetadataSnapshot, error) {
	if err := s.ready(ctx); err != nil {
		return DeliveryMetadataSnapshot{}, err
	}
	if expectedRevision < 0 || expectedRevision == math.MaxInt64 {
		return DeliveryMetadataSnapshot{}, ErrDeliveryMetadataInvalid
	}
	var revision int64
	err := s.db.QueryRow(ctx, `UPDATE mimas.backup_telegram_metadata SET revision=revision+1,
		chat_id=NULL, token_id=NULL, token_revision=NULL WHERE singleton AND revision=$1
		RETURNING revision`, expectedRevision).Scan(&revision)
	if err != nil {
		return DeliveryMetadataSnapshot{}, metadataWriteError(ctx, err)
	}
	if err := ctx.Err(); err != nil {
		return DeliveryMetadataSnapshot{}, err
	}
	if revision != expectedRevision+1 {
		return DeliveryMetadataSnapshot{}, ErrDeliveryMetadataUnavailable
	}
	return DeliveryMetadataSnapshot{Revision: revision}, nil
}

func metadataWriteError(ctx context.Context, err error) error {
	if errors.Is(err, pgx.ErrNoRows) {
		return metadataFailure(ctx, ErrDeliveryMetadataConflict)
	}
	return metadataFailure(ctx, ErrDeliveryMetadataUnavailable)
}
