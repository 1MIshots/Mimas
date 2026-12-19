package crypto

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"math"
	"regexp"

	"github.com/1mishots/mimas/panel/internal/keypurpose"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"
)

const (
	telegramTokenTable  = "mimas.backup_telegram_tokens"
	telegramTokenColumn = "token_envelope"
	maxTelegramToken    = 256
	telegramEnvelopeGap = 44 // existing ADR-0003 envelope, nonce and tag
)

var (
	ErrTelegramTokenInvalid     = errors.New("backup Telegram credential input is invalid")
	ErrTelegramTokenConflict    = errors.New("backup Telegram credential changed or already exists")
	ErrTelegramTokenUnavailable = errors.New("backup Telegram credential is unavailable")
	ErrTelegramTokenUse         = errors.New("backup Telegram credential could not be used")
	telegramTokenSyntax         = regexp.MustCompile(`^[0-9]+:[A-Za-z0-9_-]+$`)
)

// TelegramTokenRef is public credential metadata. It contains neither the
// token nor its envelope. Revision changes on token replacement, not DEK
// re-encryption. It lets an authorized caller detect a stale rotation.
type TelegramTokenRef struct {
	ID       string
	Revision int64
}

type telegramTokenDB interface {
	Exec(context.Context, string, ...any) (pgconn.CommandTag, error)
	QueryRow(context.Context, string, ...any) pgx.Row
}

type telegramTokenCipher interface {
	Encrypt(context.Context, Location, []byte) ([]byte, error)
	Decrypt(context.Context, Location, []byte) ([]byte, error)
}

// TelegramTokenStore only persists a backup bot credential. It does not
// activate delivery or authenticate users; a future integration must enforce
// confirmed Administrator authorization for Create/Rotate and rebind/disable
// an existing sender when its credential revision changes. Only a trusted
// outbound adapter may call WithToken. Never call it from a settings handler.
//
// Ring operations own separate key transactions. This API therefore takes a
// pool, not a caller's transaction (see Ring's lock-order contract).
type TelegramTokenStore struct {
	db     telegramTokenDB
	cipher telegramTokenCipher
}

func (*TelegramTokenStore) Format(s fmt.State, _ rune) {
	_, _ = io.WriteString(s, "[backup Telegram credential store redacted]")
}

func NewTelegramTokenStore(pool *pgxpool.Pool, ring *Ring) (*TelegramTokenStore, error) {
	if pool == nil || ring == nil || ring.pool == nil || pool != ring.pool {
		return nil, ErrTelegramTokenInvalid
	}
	return newTelegramTokenStore(pool, ring)
}

func newTelegramTokenStore(db telegramTokenDB, cipher telegramTokenCipher) (*TelegramTokenStore, error) {
	if db == nil || cipher == nil {
		return nil, ErrTelegramTokenInvalid
	}
	return &TelegramTokenStore{db: db, cipher: cipher}, nil
}

func telegramTokenLocation(id string) Location {
	return Location{Purpose: keypurpose.BackupTelegramToken, Table: telegramTokenTable, Column: telegramTokenColumn, RowID: id}
}

func validTelegramTokenID(id string) bool {
	if len(id) != 36 || id[14] != '4' || !bytes.ContainsRune([]byte("89ab"), rune(id[19])) {
		return false
	}
	_, err := uuidBytes(id)
	return err == nil
}

func validStoredTelegramToken(token []byte) bool {
	return len(token) <= maxTelegramToken && telegramTokenSyntax.Match(token)
}

func (s *TelegramTokenStore) ready(ctx context.Context) error {
	if ctx == nil {
		return ErrTelegramTokenInvalid
	}
	if s == nil || s.db == nil || s.cipher == nil {
		return ErrTelegramTokenUnavailable
	}
	return telegramTokenContext(ctx)
}

func telegramTokenContext(ctx context.Context) error {
	if err := ctx.Err(); err != nil {
		if errors.Is(err, context.DeadlineExceeded) {
			return context.DeadlineExceeded
		}
		return context.Canceled
	}
	return nil
}

func telegramTokenFailure(ctx context.Context, failure error) error {
	if err := telegramTokenContext(ctx); err != nil {
		return err
	}
	return failure
}

func (s *TelegramTokenStore) sealToken(ctx context.Context, id string, input []byte) ([]byte, error) {
	// Clear our copy, never the request owner's buffer.
	plain := bytes.Clone(input)
	defer clear(plain)
	sealed, err := s.cipher.Encrypt(ctx, telegramTokenLocation(id), plain)
	if err != nil || len(sealed) != telegramEnvelopeGap+len(input) {
		return nil, telegramTokenFailure(ctx, ErrTelegramTokenUnavailable)
	}
	return sealed, nil
}

// Create allocates a UUID before encryption. The only row write is a single
// ciphertext-only INSERT. A simultaneous first write wins once.
func (s *TelegramTokenStore) Create(ctx context.Context, token []byte) (TelegramTokenRef, error) {
	if err := s.ready(ctx); err != nil {
		return TelegramTokenRef{}, err
	}
	if !validStoredTelegramToken(token) {
		return TelegramTokenRef{}, ErrTelegramTokenInvalid
	}
	id, err := NewID()
	if err != nil {
		return TelegramTokenRef{}, ErrTelegramTokenUnavailable
	}
	sealed, err := s.sealToken(ctx, id, token)
	if err != nil {
		return TelegramTokenRef{}, err
	}
	if err := telegramTokenContext(ctx); err != nil {
		return TelegramTokenRef{}, err
	}
	tag, err := s.db.Exec(ctx, `INSERT INTO mimas.backup_telegram_tokens (id, token_envelope)
		VALUES ($1, $2) ON CONFLICT DO NOTHING`, id, sealed)
	if err != nil {
		return TelegramTokenRef{}, telegramTokenFailure(ctx, ErrTelegramTokenUnavailable)
	}
	switch tag.RowsAffected() {
	case 0:
		return TelegramTokenRef{}, ErrTelegramTokenConflict
	case 1:
		return TelegramTokenRef{ID: id, Revision: 1}, nil
	default:
		return TelegramTokenRef{}, ErrTelegramTokenUnavailable
	}
}

// Reference returns just the singleton's UUID and revision. No row is
// unavailable, not an empty token and not a request to configure one.
func (s *TelegramTokenStore) Reference(ctx context.Context) (TelegramTokenRef, error) {
	if err := s.ready(ctx); err != nil {
		return TelegramTokenRef{}, err
	}
	var ref TelegramTokenRef
	if err := s.db.QueryRow(ctx, `SELECT id::text, revision FROM mimas.backup_telegram_tokens WHERE singleton`).Scan(&ref.ID, &ref.Revision); err != nil || !validTelegramTokenID(ref.ID) || ref.Revision < 1 {
		return TelegramTokenRef{}, telegramTokenFailure(ctx, ErrTelegramTokenUnavailable)
	}
	return ref, nil
}

// Rotate replaces the token only while the durable revision still matches;
// stale authorization cannot overwrite a newer token. Only ciphertext is
// passed to SQL, and changing tokens does not rotate the purpose's DEK.
func (s *TelegramTokenStore) Rotate(ctx context.Context, rowID string, expectedRevision int64, token []byte) (TelegramTokenRef, error) {
	if err := s.ready(ctx); err != nil {
		return TelegramTokenRef{}, err
	}
	if !validTelegramTokenID(rowID) || expectedRevision < 1 || expectedRevision == math.MaxInt64 || !validStoredTelegramToken(token) {
		return TelegramTokenRef{}, ErrTelegramTokenInvalid
	}
	sealed, err := s.sealToken(ctx, rowID, token)
	if err != nil {
		return TelegramTokenRef{}, err
	}
	if err := telegramTokenContext(ctx); err != nil {
		return TelegramTokenRef{}, err
	}
	tag, err := s.db.Exec(ctx, `UPDATE mimas.backup_telegram_tokens SET token_envelope = $1, revision = revision + 1
		WHERE id = $2 AND revision = $3`, sealed, rowID, expectedRevision)
	if err != nil {
		return TelegramTokenRef{}, telegramTokenFailure(ctx, ErrTelegramTokenUnavailable)
	}
	switch tag.RowsAffected() {
	case 0:
		return TelegramTokenRef{}, ErrTelegramTokenConflict
	case 1:
		return TelegramTokenRef{ID: rowID, Revision: expectedRevision + 1}, nil
	default:
		return TelegramTokenRef{}, ErrTelegramTokenUnavailable
	}
}

// WithToken obtains exactly the requested row and revision for trusted
// outbound use, not for presentation. A stale reference must not resolve the
// replacement token. The callback must not retain, log or expose the
// temporary plaintext; it is cleared on return. No third-party error is
// wrapped. The caller coordinates the outbound worker with revocation and
// rotation: after this read a rotation may still race with an old in-flight
// callback, which cannot be undone here.
func (s *TelegramTokenStore) WithToken(ctx context.Context, ref TelegramTokenRef, use func([]byte) error) error {
	if err := s.ready(ctx); err != nil {
		return err
	}
	if !validTelegramTokenID(ref.ID) || ref.Revision < 1 || use == nil {
		return ErrTelegramTokenInvalid
	}
	var value []byte
	if err := s.db.QueryRow(ctx, `SELECT token_envelope FROM mimas.backup_telegram_tokens WHERE id = $1 AND revision = $2`, ref.ID, ref.Revision).Scan(&value); err != nil || len(value) <= telegramEnvelopeGap || len(value) > telegramEnvelopeGap+maxTelegramToken {
		return telegramTokenFailure(ctx, ErrTelegramTokenUnavailable)
	}
	if err := telegramTokenContext(ctx); err != nil {
		return err
	}
	plain, err := s.cipher.Decrypt(ctx, telegramTokenLocation(ref.ID), value)
	defer clear(plain)
	if err != nil || !validStoredTelegramToken(plain) {
		return telegramTokenFailure(ctx, ErrTelegramTokenUnavailable)
	}
	if err := telegramTokenContext(ctx); err != nil {
		return err
	}
	if err := use(plain); err != nil {
		return telegramTokenFailure(ctx, ErrTelegramTokenUse)
	}
	return nil
}
