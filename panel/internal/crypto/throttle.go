package crypto

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"errors"
	"fmt"
	"time"

	"github.com/1mishots/mimas/panel/internal/audit"
	"github.com/1mishots/mimas/panel/internal/keypurpose"
	"github.com/jackc/pgx/v5"
)

// ThrottleTransition is the ADR-0028 window: ThrottleRetention (one day)
// plus an hour, counted from the creation of the current version. Migration
// 19 checks the same interval in the database.
const ThrottleTransition = 25 * time.Hour

// ErrThrottleTransition refuses a login-throttle rotation while the previous
// version (the SHA-256 version 0 included) is not retired.
var ErrThrottleTransition = errors.New("the previous login-throttle key version is not retired yet; wait for the transition window")

// ThrottleKey is the counter key of one name under one key version.
// Version 0 is the unkeyed SHA-256 of migration 15.
type ThrottleKey struct {
	Version int64
	Key     []byte
}

func throttleMAC(key Key, username string) []byte {
	mac := hmac.New(sha256.New, key.value[:])
	mac.Write([]byte("mimas-login-throttle-v2\n"))
	mac.Write([]byte(username))
	return mac.Sum(nil)
}

func legacyThrottleKey(username string) []byte {
	sum := sha256.Sum256([]byte("mimas-login-throttle-v1\n" + username))
	return sum[:]
}

func legacyRetired(ctx context.Context, tx pgx.Tx) (bool, error) {
	var retired bool
	if err := tx.QueryRow(ctx, `SELECT retired_at IS NOT NULL FROM mimas.login_throttle_legacy WHERE singleton`).Scan(&retired); err != nil {
		return false, ErrKey
	}
	return retired, nil
}

// LoginThrottleKeys gives the counter keys of username under every version
// that acts (ADR-0028), the current one first; a login checks all of them
// on every attempt. Call it before opening the login transaction: like every
// Ring method it uses its own transaction. It changes nothing, so logins do
// not wait for each other here, only for rotations.
func (r *Ring) LoginThrottleKeys(ctx context.Context, username string) ([]ThrottleKey, error) {
	var out []ThrottleKey
	err := r.withKeysShared(ctx, func(tx pgx.Tx, keys []dataKey) error {
		retired, err := legacyRetired(ctx, tx)
		if err != nil {
			return err
		}
		current, err := activeKey(keys, keypurpose.LoginThrottle)
		if err != nil {
			return err
		}
		out = append(out, ThrottleKey{Version: current.version, Key: throttleMAC(current.key, username)})
		for _, k := range keys {
			if k.purpose == keypurpose.LoginThrottle && !k.active && !k.retired {
				out = append(out, ThrottleKey{Version: k.version, Key: throttleMAC(k.key, username)})
			}
		}
		if !retired {
			out = append(out, ThrottleKey{Version: 0, Key: legacyThrottleKey(username)})
		}
		if len(out) > 2 {
			return fmt.Errorf("%w: more than two login-throttle versions act", ErrKey)
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	return out, nil
}

func throttleRotationAllowed(ctx context.Context, tx pgx.Tx, keys []dataKey) error {
	retired, err := legacyRetired(ctx, tx)
	if err != nil {
		return err
	}
	if !retired {
		return ErrThrottleTransition
	}
	for _, k := range keys {
		if k.purpose == keypurpose.LoginThrottle && !k.active && !k.retired {
			return ErrThrottleTransition
		}
	}
	return nil
}

func throttleWindow() string {
	return fmt.Sprintf("%d seconds", int64(ThrottleTransition/time.Second))
}

// removeCounters deletes the counters of an old version without waiting:
// a counter a login holds right now is left for the next round. It tells
// whether none is left.
func removeCounters(ctx context.Context, tx pgx.Tx, version int64) (int, bool, error) {
	var removed int
	if err := tx.QueryRow(ctx, `WITH gone AS (
			DELETE FROM mimas.login_throttle WHERE (key_version, name_key) IN (
				SELECT key_version, name_key FROM mimas.login_throttle WHERE key_version = $1 FOR UPDATE SKIP LOCKED)
			RETURNING 1)
		SELECT count(*) FROM gone`, version).Scan(&removed); err != nil {
		return 0, false, err
	}
	var left bool
	if err := tx.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM mimas.login_throttle WHERE key_version = $1)`, version).Scan(&left); err != nil {
		return 0, false, err
	}
	return removed, !left, nil
}

// RetireLoginThrottle is the counters' maintenance (ADR-0028): once the
// window after the current version's creation has passed, it removes the
// counters left under the previous version, retires that version (for
// version 0, its marker) and records it in the audit log. It is the only
// code that retires a login-throttle version; it returns how many it retired.
func (r *Ring) RetireLoginThrottle(ctx context.Context) (int, error) {
	retiredVersions := 0
	err := r.withKeys(ctx, func(tx pgx.Tx, keys []dataKey) error {
		legacyDone, err := legacyRetired(ctx, tx)
		if err != nil {
			return err
		}
		due := func(next int64) (bool, error) {
			var ok bool
			err := tx.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM mimas.encryption_keys
				WHERE purpose = $1 AND version = $2 AND created_at <= now() - $3::interval)`,
				keypurpose.LoginThrottle, next, throttleWindow()).Scan(&ok)
			return ok, err
		}
		if !legacyDone {
			ready, err := due(1)
			if err != nil {
				return err
			}
			if ready {
				removed, empty, err := removeCounters(ctx, tx, 0)
				if err != nil {
					return err
				}
				if empty {
					if _, err := tx.Exec(ctx, `UPDATE mimas.login_throttle_legacy SET retired_at = now() WHERE singleton`); err != nil {
						return err
					}
					retiredVersions++
					if err := audit.Record(ctx, tx, audit.Event{Action: "login_throttle.legacy.retire",
						Details: map[string]any{"version": 0, "removed_counters": removed}}); err != nil {
						return err
					}
				}
			}
		}
		for _, old := range keys {
			if old.purpose != keypurpose.LoginThrottle || old.active || old.retired {
				continue
			}
			ready, err := due(old.version + 1)
			if err != nil || !ready {
				return err
			}
			removed, empty, err := removeCounters(ctx, tx, old.version)
			if err != nil || !empty {
				return err
			}
			if _, err := tx.Exec(ctx, `UPDATE mimas.encryption_keys SET retired_at = now() WHERE key_id = $1`, old.id); err != nil {
				return err
			}
			retiredVersions++
			if err := audit.Record(ctx, tx, audit.Event{Action: "keyring.dek.retire", TargetKind: "encryption_key", TargetID: old.id,
				Details: map[string]any{"purpose": old.purpose, "version": old.version, "removed_counters": removed}}); err != nil {
				return err
			}
		}
		return nil
	})
	if err != nil {
		return 0, err
	}
	return retiredVersions, nil
}
