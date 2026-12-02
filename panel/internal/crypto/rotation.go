package crypto

import (
	"context"
	"errors"

	"github.com/1mishots/mimas/panel/internal/audit"
	"github.com/1mishots/mimas/panel/internal/keypurpose"
	"github.com/jackc/pgx/v5"
)

// RotateKEK rewraps every DEK atomically. Stop serve first, create a new
// private KEK file, run this with the OLD config, then change kek_file and
// restart. If the commit outcome is uncertain, Open determines which file
// is current; no file is overwritten or silently regenerated.
func (r *Ring) RotateKEK(ctx context.Context, next Key) error {
	if next == r.kek {
		return errors.New("new KEK must differ from the current one")
	}
	return r.withKeys(ctx, func(tx pgx.Tx, keys []dataKey) error {
		for _, k := range keys {
			wrapped, err := encrypt(next, wrapAAD(k.id, k.purpose, k.version), k.key.value[:])
			if err != nil {
				return err
			}
			if _, err = tx.Exec(ctx, `UPDATE mimas.encryption_keys SET wrapped=$1 WHERE key_id=$2`, wrapped, k.id); err != nil {
				return errors.New("cannot rewrap data keys")
			}
		}
		check, err := encrypt(next, []byte("mimas-kek-check-v1"), []byte(controlValue))
		if err != nil {
			return err
		}
		if _, err = tx.Exec(ctx, `UPDATE mimas.keyring_control SET wrapped_check=$1 WHERE singleton`, check); err != nil {
			return errors.New("cannot rewrap control value")
		}
		return audit.Record(ctx, tx, audit.Event{Action: "keyring.kek.rotate", Details: map[string]any{"versions": len(keys)}})
	})
}

// RotateDEK makes a new version of purpose the writing one. For the HMAC
// key of the login counters (ADR-0028) at most two versions act at once:
// the rotation waits until the previous version, the SHA-256 version 0
// included, is retired by the counters' maintenance.
func (r *Ring) RotateDEK(ctx context.Context, purpose string) error {
	if !registryPurpose(purpose) {
		return ErrKey
	}
	return r.withKeys(ctx, func(tx pgx.Tx, keys []dataKey) error {
		old, err := activeKey(keys, purpose)
		if err != nil {
			return err
		}
		if purpose == keypurpose.LoginThrottle {
			if err := throttleRotationAllowed(ctx, tx, keys); err != nil {
				return err
			}
		}
		if _, err = tx.Exec(ctx, `UPDATE mimas.encryption_keys SET write_active=false WHERE key_id=$1`, old.id); err != nil {
			return err
		}
		next, err := insertKey(ctx, tx, r.kek, purpose, old.version+1)
		if err != nil {
			return err
		}
		return audit.Record(ctx, tx, audit.Event{Action: "keyring.dek.rotate", TargetKind: "encryption_key", TargetID: next.id, Details: map[string]any{"purpose": purpose, "version": next.version}})
	})
}

// Reencrypt performs at most batch row updates per transaction. It resumes
// after crashes: only values still referencing a non-writing DEK are moved.
// Retirement and its audit record commit only after all such values are gone.
func (r *Ring) Reencrypt(ctx context.Context, batch int) (int, error) {
	if batch < 1 || batch > 1000 {
		return 0, errors.New("reencryption batch must be 1-1000")
	}
	moved := 0
	err := r.withKeys(ctx, func(tx pgx.Tx, keys []dataKey) error {
		var events []audit.Event
		cols, err := encryptedColumns(ctx, tx)
		if err != nil {
			return err
		}
		for _, old := range keys {
			// No ciphertext refers to the login-throttle key: only the
			// counters' maintenance retires it, after its window (ADR-0028).
			if old.active || old.retired || old.purpose == keypurpose.LoginThrottle {
				continue
			}
			next, err := activeKey(keys, old.purpose)
			if err != nil {
				return err
			}
			complete := true
			for _, col := range cols {
				if col.purpose != old.purpose {
					continue
				}
				table := pgx.Identifier{"mimas", col.table}.Sanitize()
				column := pgx.Identifier{col.column}.Sanitize()
				pk := pgx.Identifier{col.pk}.Sanitize()
				rows, err := tx.Query(ctx, `SELECT `+pk+`::text,`+column+` FROM `+table+` WHERE `+column+` IS NOT NULL AND substring(`+column+` from 1 for 16)=uuid_send($1::uuid) ORDER BY `+pk+` LIMIT $2 FOR UPDATE`, old.id, batch-moved)
				if err != nil {
					return err
				}
				type item struct {
					id    string
					value []byte
				}
				var items []item
				for rows.Next() {
					var v item
					if err := rows.Scan(&v.id, &v.value); err != nil {
						rows.Close()
						return err
					}
					items = append(items, v)
				}
				rows.Close()
				if rows.Err() != nil {
					return rows.Err()
				}
				for _, v := range items {
					where := Location{Purpose: col.purpose, Table: "mimas." + col.table, Column: col.column, RowID: v.id}
					plain, err := unseal(old.key, old.id, where, v.value)
					if err != nil {
						return err
					}
					if err := reserveUse(ctx, tx, next.id); err != nil {
						clear(plain)
						return err
					}
					value, err := seal(next.key, next.id, where, plain)
					clear(plain)
					if err != nil {
						return err
					}
					if _, err = tx.Exec(ctx, `UPDATE `+table+` SET `+column+`=$1 WHERE `+pk+`=$2 AND `+column+`=$3`, value, v.id, v.value); err != nil {
						return errors.New("cannot persist reencrypted value")
					}
					moved++
				}
				if moved == batch {
					complete = false
					break
				}
			}
			if complete {
				if _, err = tx.Exec(ctx, `UPDATE mimas.encryption_keys SET retired_at=now() WHERE key_id=$1`, old.id); err != nil {
					return err
				}
				events = append(events, audit.Event{Action: "keyring.dek.retire", TargetKind: "encryption_key", TargetID: old.id, Details: map[string]any{"purpose": old.purpose, "version": old.version}})
			}
			if moved == batch {
				break
			}
		}
		if moved > 0 {
			events = append(events, audit.Event{Action: "keyring.reencrypt", Details: map[string]any{"rows": moved}})
		}
		for _, event := range events {
			if err := audit.Record(ctx, tx, event); err != nil {
				return err
			}
		}
		return nil
	})
	if err != nil {
		return 0, err
	}
	return moved, nil
}
