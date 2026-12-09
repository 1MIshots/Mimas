package crypto

import (
	"context"

	"github.com/jackc/pgx/v5"
)

// LoadKeyFileForBackup reads one validated file descriptor, returning the
// key and its bytes for the encrypted archive only. The caller must clear
// the returned bytes after streaming them; never format or log them.
func LoadKeyFileForBackup(path string) (Key, []byte, error) {
	return loadKeyFile(path)
}

// ValidateBackupKey verifies an existing registry in the caller's exported
// read-only snapshot. It never initializes keys or opens another transaction.
func ValidateBackupKey(ctx context.Context, tx pgx.Tx, key Key) error {
	r := &Ring{kek: key}
	keys, err := r.readKeys(ctx, tx)
	for i := range keys {
		clear(keys[i].key.value[:])
	}
	return err
}

// ValidateBackupKeyBytes checks the KEK from an already verified backup
// against the restored registry without writing a key file.
func ValidateBackupKeyBytes(ctx context.Context, tx pgx.Tx, raw [32]byte) error {
	defer clear(raw[:])
	return ValidateBackupKey(ctx, tx, Key{value: raw})
}

// WriteKeyFile puts the KEK from a verified backup into a new private file;
// like InitKeyFile it never opens or changes an existing one.
func WriteKeyFile(path string, raw [32]byte) error {
	defer clear(raw[:])
	return writeKeyFile(path, raw[:])
}
