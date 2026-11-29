// Package auth implements administrator authentication for the panel
// (ADR-0017): the one-time setup of the first administrator, password login,
// server-side sessions and scoped API tokens. Only digests of tokens and
// salted PBKDF2 hashes of passwords are stored; no secret is ever logged.
package auth

import (
	"crypto/pbkdf2"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base64"
	"errors"
	"strconv"
	"strings"
	"unicode/utf8"
)

const (
	// DefaultIterations is the OWASP recommendation for PBKDF2-HMAC-SHA256.
	DefaultIterations = 600_000
	// Bounds for a stored hash: a row written by an attacker must not make a
	// login burn the CPU, and a broken row must not verify.
	minIterations    = 1000
	maxIterations    = 10_000_000
	saltBytes        = 16
	keyBytes         = 32
	minPasswordRunes = 15
	maxPasswordBytes = 1024
	hashAlgorithm    = "pbkdf2-sha256"
)

// ErrWeakPassword is returned for a password outside the length policy.
var ErrWeakPassword = errors.New("password must be at least 15 characters and at most 1024 bytes of valid UTF-8")

var errMalformedHash = errors.New("stored password hash is malformed")

// Hasher hashes passwords with PBKDF2-HMAC-SHA256. The zero value uses
// DefaultIterations; tests may lower the cost.
type Hasher struct {
	Iterations int
}

func (h Hasher) iterations() int {
	if h.Iterations == 0 {
		return DefaultIterations
	}
	return h.Iterations
}

// CheckPassword applies the length policy without hashing.
func CheckPassword(password string) error {
	if !utf8.ValidString(password) || len(password) > maxPasswordBytes || utf8.RuneCountInString(password) < minPasswordRunes {
		return ErrWeakPassword
	}
	return nil
}

// Hash returns "pbkdf2-sha256$<iterations>$<salt>$<key>" (base64url, no padding).
func (h Hasher) Hash(password string) (string, error) {
	if err := CheckPassword(password); err != nil {
		return "", err
	}
	salt := make([]byte, saltBytes)
	if _, err := rand.Read(salt); err != nil {
		return "", err
	}
	iterations := h.iterations()
	key, err := pbkdf2.Key(sha256.New, password, salt, iterations, keyBytes)
	if err != nil {
		return "", err
	}
	enc := base64.RawURLEncoding
	return hashAlgorithm + "$" + strconv.Itoa(iterations) + "$" + enc.EncodeToString(salt) + "$" + enc.EncodeToString(key), nil
}

// Verify reports whether password matches stored. The parameters come from
// the stored value, so a later rise of the cost keeps old hashes valid.
func (h Hasher) Verify(stored, password string) (bool, error) {
	parts := strings.Split(stored, "$")
	if len(parts) != 4 || parts[0] != hashAlgorithm {
		return false, errMalformedHash
	}
	iterations, err := strconv.Atoi(parts[1])
	if err != nil || iterations < minIterations || iterations > maxIterations {
		return false, errMalformedHash
	}
	enc := base64.RawURLEncoding
	salt, err := enc.DecodeString(parts[2])
	if err != nil || len(salt) < saltBytes {
		return false, errMalformedHash
	}
	want, err := enc.DecodeString(parts[3])
	if err != nil || len(want) != keyBytes {
		return false, errMalformedHash
	}
	if len(password) > maxPasswordBytes {
		return false, nil
	}
	got, err := pbkdf2.Key(sha256.New, password, salt, iterations, keyBytes)
	if err != nil {
		return false, err
	}
	return subtle.ConstantTimeCompare(got, want) == 1, nil
}
