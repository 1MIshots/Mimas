package auth

import (
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha1"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base32"
	"encoding/binary"
	"fmt"
	"strings"
)

// RFC 6238 on the standard library (ADR-0023 п.6): HMAC-SHA1, 30-second
// steps, 6 digits, one step back and forward. No dependency.
const (
	totpPeriod        = 30
	totpDigits        = 6
	totpSeedBytes     = 20 // п.8
	recoveryCodeCount = 10 // п.9
	recoveryCodeBytes = 10 // 80 bits
)

var seedEncoding = base32.StdEncoding.WithPadding(base32.NoPadding)

// totpCode is the code of step (RFC 4226 dynamic truncation).
func totpCode(seed []byte, step int64) string {
	var counter [8]byte
	binary.BigEndian.PutUint64(counter[:], uint64(step))
	mac := hmac.New(sha1.New, seed)
	mac.Write(counter[:])
	sum := mac.Sum(nil)
	offset := sum[len(sum)-1] & 0x0f
	value := binary.BigEndian.Uint32(sum[offset:offset+4]) & 0x7fffffff
	return fmt.Sprintf("%06d", value%1_000_000)
}

// validCode: exactly six ASCII digits.
func validCode(code string) bool {
	if len(code) != totpDigits {
		return false
	}
	for i := 0; i < len(code); i++ {
		if code[i] < '0' || code[i] > '9' {
			return false
		}
	}
	return true
}

// matchStep returns the step of now-1, now or now+1 whose code is code; of
// several (a collision) the latest. Every candidate is compared, in constant
// time, so the answer time does not tell which one matched.
func matchStep(seed []byte, code string, now int64) (int64, bool) {
	if !validCode(code) {
		return 0, false
	}
	var step int64
	found := 0
	for s := now - 1; s <= now+1; s++ {
		match := subtle.ConstantTimeCompare([]byte(totpCode(seed, s)), []byte(code))
		found |= match
		if match == 1 {
			step = s
		}
	}
	return step, found == 1
}

func newSeed() []byte {
	seed := make([]byte, totpSeedBytes)
	_, _ = rand.Read(seed) // crypto/rand never fails (Go 1.24+)
	return seed
}

// seedKey is the key for manual entry: base32 without padding.
func seedKey(seed []byte) string { return seedEncoding.EncodeToString(seed) }

// otpauthURI is the link an authenticator reads (a QR code of it is ADR-0022).
// The username is [a-z0-9._-] only, so it needs no escaping.
func otpauthURI(username, key string) string {
	return "otpauth://totp/Mimas:" + username + "?secret=" + key + "&issuer=Mimas&algorithm=SHA1&digits=6&period=30"
}

// newRecoveryCodes makes the one-time recovery codes (п.9) and their
// digests; only the digests are stored.
func newRecoveryCodes() (codes []string, digests [][]byte, err error) {
	for range recoveryCodeCount {
		raw := make([]byte, recoveryCodeBytes)
		if _, err := rand.Read(raw); err != nil {
			return nil, nil, err
		}
		text := strings.ToLower(seedEncoding.EncodeToString(raw)) // 16 characters
		codes = append(codes, text[0:4]+"-"+text[4:8]+"-"+text[8:12]+"-"+text[12:16])
		sum := sha256.Sum256(raw)
		digests = append(digests, sum[:])
	}
	return codes, digests, nil
}

// recoveryDigest gives the digest of a typed recovery code: case, spaces
// and dashes do not matter. 80 random bits need no slow hash (п.9).
func recoveryDigest(typed string) ([]byte, bool) {
	text := strings.ToUpper(strings.NewReplacer("-", "", " ", "").Replace(typed))
	if len(text) != 16 {
		return nil, false
	}
	raw, err := seedEncoding.DecodeString(text) // 16 characters are 80 bits exactly: one spelling each
	if err != nil || len(raw) != recoveryCodeBytes {
		return nil, false
	}
	sum := sha256.Sum256(raw)
	return sum[:], true
}
