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
	// KindRecovery is a one-time token from the host that recovers an
	// administrator's access (ADR-0026 п. 8); never a bearer credential.
	KindRecovery Kind = "mimas_recovery_"
	// KindCSRF is the CSRF token of a cookie session (ADR-0023): its own
	// random value, never a credential (kindOf does not accept it).
	KindCSRF    Kind = "mimas_csrf_"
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
// TokenKind tells the kind of a well-formed token from its prefix, without
// the database; a listener refuses the other kind before a lookup (ADR-0026).
func TokenKind(token string) (Kind, bool) { return kindOf(token) }

func kindOf(token string) (Kind, bool) {
	for _, kind := range []Kind{KindSetup, KindSession, KindAPI, KindRecovery} {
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

// ValidSessionToken checks the wire format of a session bearer.
func ValidSessionToken(token string) bool {
	kind, ok := kindOf(token)
	return ok && kind == KindSession
}

// csrfKind validates the exact shape of a CSRF token.
func csrfKind(token string) (Kind, bool) {
	body, found := strings.CutPrefix(token, string(KindCSRF))
	if !found || len(body) != encodedLength {
		return "", false
	}
	if raw, err := base64.RawURLEncoding.Strict().DecodeString(body); err != nil || len(raw) != randomBytes {
		return "", false
	}
	return KindCSRF, true
}

// digest is what the database stores and indexes; the token itself is never stored.
func digest(token string) []byte {
	sum := sha256.Sum256([]byte(token))
	return sum[:]
}
