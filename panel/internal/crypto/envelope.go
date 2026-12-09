// Package crypto implements ADR-0003/0027: envelope encryption in the
// application. Keys and plaintext never become SQL parameters or log fields.
// All Ring methods use their own connection/transaction: call them before
// opening a service transaction, never while holding its locks.
package crypto

import (
	"crypto/aes"
	"crypto/cipher"
	"crypto/rand"
	"encoding/binary"
	"encoding/hex"
	"errors"
	"fmt"
	"github.com/1mishots/mimas/panel/internal/keypurpose"
	"io"
	"os"
	"regexp"
	"runtime"
	"strings"
)

var ErrKey = errors.New("encryption key is unavailable or invalid")
var errKeyFile = fmt.Errorf("%w: check kek_file (private 32-byte file or protected systemd credential)", ErrKey)
var ErrCiphertext = errors.New("encrypted value or its context is invalid")

type Key struct{ value [32]byte }

func (Key) Format(s fmt.State, _ rune) { _, _ = io.WriteString(s, "[redacted]") }

func (Key) String() string   { return "[redacted]" }
func (Key) GoString() string { return "[redacted]" }

type Location struct{ Purpose, Table, Column, RowID string }

func Purposes() []string {
	return keypurpose.List()
}
func validPurpose(p string) bool {
	for _, known := range Purposes() {
		if p == known {
			return true
		}
	}
	return false
}

var identifier = regexp.MustCompile(`^[a-z][a-z0-9_]*$`)

func generateKey() (Key, error) {
	var key Key
	if _, err := rand.Read(key.value[:]); err != nil {
		return Key{}, ErrKey
	}
	return key, nil
}

// InitKeyFile never opens or changes an existing file, including a symlink.
func InitKeyFile(path string) error {
	key, err := generateKey()
	if err != nil {
		return err
	}
	defer clear(key.value[:])
	return writeKeyFile(path, key.value[:])
}

func writeKeyFile(path string, value []byte) error {
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0400)
	if err != nil {
		return errors.New("cannot create a new KEK file")
	}
	_, err = f.Write(value)
	if err == nil {
		err = f.Sync()
	}
	if closed := f.Close(); err == nil {
		err = closed
	}
	if err != nil {
		_ = os.Remove(path)
		return errors.New("cannot persist the KEK file")
	}
	return nil
}

func LoadKeyFile(path string) (Key, error) {
	key, data, err := loadKeyFile(path)
	clear(data)
	return key, err
}

func loadKeyFile(path string) (Key, []byte, error) {
	f, err := os.Open(path)
	if err != nil {
		return Key{}, nil, errKeyFile
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil || !info.Mode().IsRegular() || (runtime.GOOS != "windows" && info.Mode().Perm()&0077 != 0 && !systemdCredentialFile(path, info)) {
		return Key{}, nil, errKeyFile
	}
	data, err := io.ReadAll(io.LimitReader(f, 33))
	if err != nil || len(data) != 32 {
		clear(data)
		return Key{}, nil, errKeyFile
	}
	var key Key
	copy(key.value[:], data)
	return key, data, nil
}

func NewID() (string, error) {
	var id [16]byte
	if _, err := rand.Read(id[:]); err != nil {
		return "", ErrKey
	}
	id[6] = id[6]&15 | 64
	id[8] = id[8]&63 | 128
	return fmt.Sprintf("%x-%x-%x-%x-%x", id[:4], id[4:6], id[6:8], id[8:10], id[10:]), nil
}
func uuidBytes(s string) ([]byte, error) {
	if len(s) != 36 || s[8] != '-' || s[13] != '-' || s[18] != '-' || s[23] != '-' {
		return nil, ErrCiphertext
	}
	data, err := hex.DecodeString(strings.ReplaceAll(s, "-", ""))
	if err != nil || len(data) != 16 || s != strings.ToLower(s) {
		return nil, ErrCiphertext
	}
	return data, nil
}

func fields(domain string, values ...string) []byte {
	out := []byte(domain)
	for _, value := range values {
		out = binary.BigEndian.AppendUint32(out, uint32(len(value)))
		out = append(out, value...)
	}
	return out
}
func aad(where Location, id string) []byte {
	return fields("mimas-aad-v1", where.Purpose, where.Table, where.Column, where.RowID, id)
}
func (where Location) valid() bool {
	_, err := uuidBytes(where.RowID)
	return err == nil && validPurpose(where.Purpose) && strings.HasPrefix(where.Table, "mimas.") && identifier.MatchString(strings.TrimPrefix(where.Table, "mimas.")) && identifier.MatchString(where.Column)
}
func gcm(key Key) cipher.AEAD {
	block, _ := aes.NewCipher(key.value[:])
	aead, _ := cipher.NewGCM(block)
	return aead
}
func encrypt(key Key, auth, plain []byte) ([]byte, error) {
	nonce := make([]byte, 12)
	if _, err := rand.Read(nonce); err != nil {
		return nil, ErrKey
	}
	return gcm(key).Seal(nonce, nonce, plain, auth), nil
}
func decrypt(key Key, auth, sealed []byte) ([]byte, error) {
	if len(sealed) < 28 {
		return nil, ErrCiphertext
	}
	plain, err := gcm(key).Open(nil, sealed[:12], sealed[12:], auth)
	if err != nil {
		return nil, ErrCiphertext
	}
	return plain, nil
}
func seal(key Key, id string, where Location, plain []byte) ([]byte, error) {
	raw, err := uuidBytes(id)
	if err != nil || !where.valid() {
		return nil, ErrCiphertext
	}
	encrypted, err := encrypt(key, aad(where, id), plain)
	if err != nil {
		return nil, err
	}
	return append(raw, encrypted...), nil
}
func unseal(key Key, id string, where Location, sealed []byte) ([]byte, error) {
	raw, err := uuidBytes(id)
	if err != nil || !where.valid() || len(sealed) < 44 || !equalID(raw, sealed[:16]) {
		return nil, ErrCiphertext
	}
	return decrypt(key, aad(where, id), sealed[16:])
}
func equalID(a, b []byte) bool { return string(a) == string(b) }
func envelopeID(data []byte) (string, error) {
	if len(data) < 44 {
		return "", ErrCiphertext
	}
	return fmt.Sprintf("%x-%x-%x-%x-%x", data[:4], data[4:6], data[6:8], data[8:10], data[10:16]), nil
}
