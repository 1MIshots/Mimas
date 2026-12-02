package crypto

import (
	"bytes"
	"crypto/hmac"
	"crypto/sha256"
	"testing"
)

// ADR-0028: the counter key is HMAC-SHA-256 with its own label; version 0
// is exactly the unkeyed digest of migration 15.
func TestThrottleMACIsLabelledHMACSHA256(t *testing.T) {
	key := testKey(t)
	mac := hmac.New(sha256.New, key.value[:])
	mac.Write([]byte("mimas-login-throttle-v2\nadmin"))
	if !bytes.Equal(throttleMAC(key, "admin"), mac.Sum(nil)) {
		t.Fatal("the counter key is not the labelled HMAC of the name")
	}
	legacy := sha256.Sum256([]byte("mimas-login-throttle-v1\nadmin"))
	if !bytes.Equal(legacyThrottleKey("admin"), legacy[:]) {
		t.Fatal("version 0 is not the digest of migration 15")
	}
}
