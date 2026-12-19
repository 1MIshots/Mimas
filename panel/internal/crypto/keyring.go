package crypto

import (
	"context"
	"errors"
	"fmt"
	"strconv"

	"github.com/1mishots/mimas/panel/internal/audit"
	"github.com/1mishots/mimas/panel/internal/keypurpose"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

// Ring deliberately does not cache DEKs: another panel process may rotate
// them. Every operation shares the transaction lock with rotations. An old
// process with an old KEK fails closed after rewrapping.
// Every method opens its OWN transaction. Never call any Ring method while
// holding a service transaction/row lock: the second connection may wait on
// a key lock whose holder is waiting on the service's row. PostgreSQL cannot
// detect that Go-side wait cycle. Encrypt before starting the service tx.
type Ring struct {
	pool *pgxpool.Pool
	kek  Key
}

func (Ring) Format(s fmt.State, _ rune) { _, _ = fmt.Fprint(s, "[keyring redacted]") }

func (*Ring) String() string   { return "[keyring redacted]" }
func (*Ring) GoString() string { return "[keyring redacted]" }

type dataKey struct {
	id, purpose     string
	version         int64
	active, retired bool
	key             Key
}

const controlValue = "mimas-keyring-check-v1"
const keyLock = "mimas.crypto_keys"

func lockKeys(ctx context.Context, tx pgx.Tx) error {
	_, err := tx.Exec(ctx, `SELECT pg_advisory_xact_lock(hashtextextended($1,0))`, keyLock)
	return err
}

// lockKeysShared lets readers that change nothing run side by side; every
// writer of the registry takes the exclusive lock above.
func lockKeysShared(ctx context.Context, tx pgx.Tx) error {
	_, err := tx.Exec(ctx, `SELECT pg_advisory_xact_lock_shared(hashtextextended($1,0))`, keyLock)
	return err
}

// registryPurposes are all purposes of the registry: those that encrypt
// and the HMAC key of the login counters (ADR-0028).
func registryPurposes() []string { return keypurpose.Registry() }
func registryPurpose(p string) bool {
	for _, known := range registryPurposes() {
		if p == known {
			return true
		}
	}
	return false
}
func wrapAAD(id, purpose string, version int64) []byte {
	return fields("mimas-keywrap-v1", id, purpose, strconv.FormatInt(version, 10))
}
func insertKey(ctx context.Context, tx pgx.Tx, kek Key, purpose string, version int64) (dataKey, error) {
	id, err := NewID()
	if err != nil {
		return dataKey{}, err
	}
	key, err := generateKey()
	if err != nil {
		return dataKey{}, err
	}
	wrapped, err := encrypt(kek, wrapAAD(id, purpose, version), key.value[:])
	if err != nil {
		return dataKey{}, err
	}
	_, err = tx.Exec(ctx, `INSERT INTO mimas.encryption_keys(key_id,purpose,version,wrapped,write_active) VALUES($1,$2,$3,$4,true)`, id, purpose, version, wrapped)
	if err != nil {
		return dataKey{}, errors.New("cannot store wrapped data key")
	}
	return dataKey{id: id, purpose: purpose, version: version, active: true, key: key}, nil
}

// Open verifies the KEK against the control value and every wrapped DEK.
// Only an empty, freshly migrated keyring is initialized automatically.
func Open(ctx context.Context, pool *pgxpool.Pool, kek Key) (*Ring, error) {
	ring := &Ring{pool: pool, kek: kek}
	err := pgx.BeginFunc(ctx, pool, func(tx pgx.Tx) error {
		if err := lockKeys(ctx, tx); err != nil {
			return err
		}
		var control []byte
		err := tx.QueryRow(ctx, `SELECT wrapped_check FROM mimas.keyring_control WHERE singleton`).Scan(&control)
		if errors.Is(err, pgx.ErrNoRows) {
			var count int
			if err := tx.QueryRow(ctx, `SELECT count(*) FROM mimas.encryption_keys`).Scan(&count); err != nil {
				return err
			}
			if count != 0 {
				return ErrKey
			}
			provisioned, err := telegramDEKProvisioned(ctx, tx)
			if err != nil || provisioned {
				return ErrKey
			}
			present, err := hasEncryptedValues(ctx, tx)
			if err != nil {
				return err
			}
			if present {
				return fmt.Errorf("%w: keyring metadata is missing while encrypted values exist; restore the key registry", ErrKey)
			}
			if err := refuseOrphanCounters(ctx, tx); err != nil {
				return err
			}
			control, err = encrypt(kek, []byte("mimas-kek-check-v1"), []byte(controlValue))
			if err != nil {
				return err
			}
			if _, err = tx.Exec(ctx, `INSERT INTO mimas.keyring_control(singleton,wrapped_check) VALUES(true,$1)`, control); err != nil {
				return errors.New("cannot initialize keyring")
			}
			for _, purpose := range registryPurposes() {
				if _, err := insertKey(ctx, tx, kek, purpose, 1); err != nil {
					return err
				}
			}
			if err := markTelegramDEKProvisioned(ctx, tx); err != nil {
				return err
			}
			if err := audit.Record(ctx, tx, audit.Event{Action: "keyring.init", Details: map[string]any{"purposes": len(registryPurposes())}}); err != nil {
				return err
			}
		} else if err != nil {
			return errors.New("cannot read keyring control")
		} else if err := ring.addMissingPurposes(ctx, tx); err != nil {
			return err
		}
		_, err = ring.readKeys(ctx, tx)
		return err
	})
	if err != nil {
		return nil, err
	}
	return ring, nil
}

func hasEncryptedValues(ctx context.Context, tx pgx.Tx) (bool, error) {
	cols, err := encryptedColumns(ctx, tx)
	if err != nil {
		return false, err
	}
	for _, col := range cols {
		var present bool
		query := `SELECT EXISTS (SELECT 1 FROM ` + pgx.Identifier{"mimas", col.table}.Sanitize() + ` WHERE ` + pgx.Identifier{col.column}.Sanitize() + ` IS NOT NULL)`
		if err := tx.QueryRow(ctx, query).Scan(&present); err != nil {
			return false, errors.New("cannot check existing encrypted values")
		}
		if present {
			return true, nil
		}
	}
	return false, nil
}

// addMissingPurposes gives an existing registry, after its KEK is verified,
// version 1 of a purpose added by a later migration only when its own guards
// prove this is its first provisioning. A missing previously provisioned
// purpose is a damaged/incomplete registry, not grounds to issue a new key
// over existing data (review of #41).
func (r *Ring) addMissingPurposes(ctx context.Context, tx pgx.Tx) error {
	if err := r.checkControl(ctx, tx); err != nil {
		return err
	}
	for _, purpose := range registryPurposes() {
		var versions int
		if err := tx.QueryRow(ctx, `SELECT count(*) FROM mimas.encryption_keys WHERE purpose = $1`, purpose).Scan(&versions); err != nil {
			return ErrKey
		}
		if purpose == keypurpose.BackupTelegramToken {
			if err := r.addBackupTelegramPurpose(ctx, tx, versions); err != nil {
				return err
			}
			continue
		}
		if versions != 0 {
			continue
		}
		if purpose != keypurpose.LoginThrottle {
			return fmt.Errorf("%w: the key registry has no key for %s; restore the key registry from a protected copy", ErrKey, purpose)
		}
		if err := refuseOrphanCounters(ctx, tx); err != nil {
			return err
		}
		retired, err := legacyRetired(ctx, tx)
		if err != nil {
			return err
		}
		if retired { // version 0 was retired a window after version 1 existed
			return fmt.Errorf("%w: the login-throttle key existed and is missing; restore the key registry", ErrKey)
		}
		if _, err := insertKey(ctx, tx, r.kek, purpose, 1); err != nil {
			return err
		}
		if err := audit.Record(ctx, tx, audit.Event{Action: "keyring.purpose.add", Details: map[string]any{"purpose": purpose}}); err != nil {
			return err
		}
	}
	return nil
}

// addBackupTelegramPurpose runs under the verified keyring's exclusive
// transaction lock. The durable one-way marker distinguishes an upgrade
// from losing all versions after provisioning, even if the token row is
// absent. The key, marker and audit event commit atomically.
func (r *Ring) addBackupTelegramPurpose(ctx context.Context, tx pgx.Tx, versions int) error {
	provisioned, err := telegramDEKProvisioned(ctx, tx)
	switch {
	case err != nil:
		return ErrKey
	case provisioned && versions != 0:
		return nil // readKeys verifies available versions and the writing key
	case provisioned || versions != 0:
		return fmt.Errorf("%w: backup Telegram key metadata is inconsistent; restore the protected key registry", ErrKey)
	}
	var present bool
	if err := tx.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM mimas.backup_telegram_tokens)`).Scan(&present); err != nil {
		return ErrKey
	}
	if present {
		return fmt.Errorf("%w: backup Telegram ciphertext exists without its key; restore the protected key registry", ErrKey)
	}
	if _, err := insertKey(ctx, tx, r.kek, keypurpose.BackupTelegramToken, 1); err != nil {
		return err
	}
	if err := markTelegramDEKProvisioned(ctx, tx); err != nil {
		return err
	}
	return audit.Record(ctx, tx, audit.Event{Action: "keyring.purpose.add", Details: map[string]any{"purpose": keypurpose.BackupTelegramToken}})
}

func telegramDEKProvisioned(ctx context.Context, tx pgx.Tx) (bool, error) {
	var provisioned bool
	err := tx.QueryRow(ctx, `SELECT provisioned FROM mimas.backup_telegram_key_state WHERE singleton`).Scan(&provisioned)
	if err != nil {
		return false, ErrKey
	}
	return provisioned, nil
}

func markTelegramDEKProvisioned(ctx context.Context, tx pgx.Tx) error {
	tag, err := tx.Exec(ctx, `UPDATE mimas.backup_telegram_key_state SET provisioned = true WHERE singleton AND NOT provisioned`)
	if err != nil || tag.RowsAffected() != 1 {
		return ErrKey
	}
	return nil
}

// refuseOrphanCounters stops a new login-throttle key from silently
// replacing one that existing counters were keyed with (their locks would
// be lost): the registry must be restored instead.
func refuseOrphanCounters(ctx context.Context, tx pgx.Tx) error {
	var orphans bool
	if err := tx.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM mimas.login_throttle WHERE key_version > 0)`).Scan(&orphans); err != nil {
		return errors.New("cannot check existing login counters")
	}
	if orphans {
		return fmt.Errorf("%w: login counters refer to a login-throttle key that is missing; restore the key registry", ErrKey)
	}
	return nil
}

func (r *Ring) checkControl(ctx context.Context, tx pgx.Tx) error {
	var check []byte
	if err := tx.QueryRow(ctx, `SELECT wrapped_check FROM mimas.keyring_control WHERE singleton`).Scan(&check); err != nil {
		return ErrKey
	}
	plain, err := decrypt(r.kek, []byte("mimas-kek-check-v1"), check)
	if err != nil || string(plain) != controlValue {
		return ErrKey
	}
	clear(plain)
	return nil
}

func (r *Ring) readKeys(ctx context.Context, tx pgx.Tx) ([]dataKey, error) {
	if err := r.checkControl(ctx, tx); err != nil {
		return nil, err
	}
	rows, err := tx.Query(ctx, `SELECT key_id::text,purpose,version,write_active,retired_at IS NOT NULL,wrapped FROM mimas.encryption_keys ORDER BY purpose,version`)
	if err != nil {
		return nil, ErrKey
	}
	defer rows.Close()
	var keys []dataKey
	active := map[string]int{}
	for rows.Next() {
		var k dataKey
		var wrapped []byte
		if err := rows.Scan(&k.id, &k.purpose, &k.version, &k.active, &k.retired, &wrapped); err != nil {
			return nil, ErrKey
		}
		if !registryPurpose(k.purpose) || (k.active && k.retired) {
			return nil, ErrKey
		}
		raw, err := decrypt(r.kek, wrapAAD(k.id, k.purpose, k.version), wrapped)
		if err != nil || len(raw) != 32 {
			return nil, ErrKey
		}
		copy(k.key.value[:], raw)
		clear(raw)
		if k.active {
			active[k.purpose]++
		}
		keys = append(keys, k)
	}
	if rows.Err() != nil {
		return nil, ErrKey
	}
	for _, purpose := range registryPurposes() {
		if active[purpose] != 1 {
			return nil, ErrKey
		}
	}
	return keys, nil
}

func (r *Ring) withKeys(ctx context.Context, fn func(pgx.Tx, []dataKey) error) error {
	return r.withKeysLocked(ctx, lockKeys, fn)
}

// withKeysShared is for operations that change nothing in the registry.
func (r *Ring) withKeysShared(ctx context.Context, fn func(pgx.Tx, []dataKey) error) error {
	return r.withKeysLocked(ctx, lockKeysShared, fn)
}

func (r *Ring) withKeysLocked(ctx context.Context, lock func(context.Context, pgx.Tx) error, fn func(pgx.Tx, []dataKey) error) error {
	return pgx.BeginFunc(ctx, r.pool, func(tx pgx.Tx) error {
		if err := lock(ctx, tx); err != nil {
			return err
		}
		keys, err := r.readKeys(ctx, tx)
		if err != nil {
			return err
		}
		defer func() {
			for i := range keys {
				clear(keys[i].key.value[:])
			}
		}()
		return fn(tx, keys)
	})
}
func activeKey(keys []dataKey, purpose string) (dataKey, error) {
	for _, k := range keys {
		if k.purpose == purpose && k.active && !k.retired {
			return k, nil
		}
	}
	return dataKey{}, ErrKey
}

// Random 96-bit GCM nonces must not be used for more than 2^32 messages
// under one DEK. The durable counter is reserved in the same transaction;
// exhaustion fails closed and requires a new DEK version.
func reserveUse(ctx context.Context, tx pgx.Tx, id string) error {
	tag, err := tx.Exec(ctx, `UPDATE mimas.encryption_keys SET uses=uses+1 WHERE key_id=$1 AND uses<4294967296 AND write_active AND retired_at IS NULL`, id)
	if err != nil || tag.RowsAffected() != 1 {
		return errors.New("data key cannot encrypt; rotate its version")
	}
	return nil
}
func decryptValue(keys []dataKey, where Location, value []byte) ([]byte, error) {
	id, err := envelopeID(value)
	if err != nil {
		return nil, err
	}
	for _, k := range keys {
		if k.id == id && k.purpose == where.Purpose && !k.retired {
			return unseal(k.key, k.id, where, value)
		}
	}
	return nil, ErrCiphertext
}

// Encrypt is for callers that insert a new row atomically with ciphertext.
// UUIDs must be allocated before this call. For existing rows use WriteSecret,
// which also serializes the write with key rotation.
func (r *Ring) Encrypt(ctx context.Context, where Location, plain []byte) ([]byte, error) {
	var value []byte
	err := r.withKeys(ctx, func(tx pgx.Tx, keys []dataKey) error {
		k, err := activeKey(keys, where.Purpose)
		if err != nil {
			return err
		}
		if err := reserveUse(ctx, tx, k.id); err != nil {
			return err
		}
		value, err = seal(k.key, k.id, where, plain)
		return err
	})
	if err != nil {
		return nil, err
	}
	return value, nil
}
func (r *Ring) Decrypt(ctx context.Context, where Location, value []byte) ([]byte, error) {
	var plain []byte
	err := r.withKeys(ctx, func(tx pgx.Tx, keys []dataKey) error {
		var err error
		plain, err = decryptValue(keys, where, value)
		return err
	})
	if err != nil {
		clear(plain)
		return nil, err
	}
	return plain, nil
}
