package auth

import (
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"strings"
)

// Kind is the prefix that tells which table a bearer token belongs to.
type Kind string

const (
	KindSetup   Kind = "mimas_setup_"
	KindSession Kind = "mimas_ses_"
	KindAPI     Kind = "mimas_api_"
	randomBytes      = 32 // 256 bits: no pepper is needed for the digest (ADR-0003)
)

var encodedLength = base64.RawURLEncoding.EncodedLen(randomBytes)

func newToken(kind Kind) (string, error) {
	raw := make([]byte, randomBytes)
	if _, err := rand.Read(raw); err != nil {
		return "", err
	}
	return string(kind) + base64.RawURLEncoding.EncodeToString(raw), nil
}

// kindOf validates the exact shape before any database lookup.
func kindOf(token string) (Kind, bool) {
	for _, kind := range []Kind{KindSetup, KindSession, KindAPI} {
		body, found := strings.CutPrefix(token, string(kind))
		if !found || len(body) != encodedLength {
			continue
		}
		if raw, err := base64.RawURLEncoding.Strict().DecodeString(body); err == nil && len(raw) == randomBytes {
			return kind, true
		}
	}
	return "", false
}

// digest is what the database stores and indexes; the token itself is never stored.
func digest(token string) []byte {
	sum := sha256.Sum256([]byte(token))
	return sum[:]
}
