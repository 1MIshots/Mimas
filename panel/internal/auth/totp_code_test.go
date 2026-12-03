package auth

import (
	"encoding/base32"
	"net/url"
	"strings"
	"testing"
)

// ADR-0023 п.6: RFC 6238 with HMAC-SHA1, 30-second steps, 6 digits. The
// vectors are those of RFC 6238 appendix B (SHA-1, seed "12345678901234567890"),
// cut to 6 digits as a 6-digit authenticator shows them.
func TestTOTPMatchesTheRFC6238Vectors(t *testing.T) {
	seed := []byte("12345678901234567890")
	for unix, want := range map[int64]string{
		59: "287082", 1111111109: "081804", 1111111111: "050471",
		1234567890: "005924", 2000000000: "279037", 20000000000: "353130",
	} {
		if got := totpCode(seed, unix/totpPeriod); got != want {
			t.Errorf("t=%d: %s, want %s", unix, got, want)
		}
	}
}

// A code is accepted one step back and one step forward (п.6), never further;
// the step returned is the one the code belongs to.
func TestACodeMatchesOnlyWithinOneStep(t *testing.T) {
	seed := []byte("12345678901234567890")
	const now = 1111111111 / totpPeriod
	for offset := int64(-3); offset <= 3; offset++ {
		step, ok := matchStep(seed, totpCode(seed, now+offset), now)
		inWindow := offset >= -1 && offset <= 1
		if ok != inWindow || ok && step != now+offset {
			t.Errorf("offset %d: step %d ok %v", offset, step, ok)
		}
	}
	for _, bad := range []string{"", "12345", "1234567", "12345a", " 12345", "１２３４５６"} {
		if _, ok := matchStep(seed, bad, now); ok {
			t.Errorf("%q matched", bad)
		}
	}
}

// The seed is 20 random bytes (п.8); the key for manual entry is its base32
// form and the otpauth link names the issuer, the account and the fixed
// parameters, so an authenticator cannot pick other ones.
func TestTheEnrollmentKeyAndLink(t *testing.T) {
	a, b := newSeed(), newSeed()
	if len(a) != 20 || string(a) == string(b) {
		t.Fatalf("seeds: %x %x", a, b)
	}
	key := seedKey(a)
	raw, err := base32.StdEncoding.WithPadding(base32.NoPadding).DecodeString(key)
	if err != nil || string(raw) != string(a) || strings.ContainsAny(key, "=") {
		t.Fatalf("key %q: %v", key, err)
	}
	u, err := url.Parse(otpauthURI("admin.ops", key))
	if err != nil {
		t.Fatal(err)
	}
	q := u.Query()
	if u.Scheme != "otpauth" || u.Host != "totp" || u.Path != "/Mimas:admin.ops" || q.Get("secret") != key || q.Get("issuer") != "Mimas" ||
		q.Get("algorithm") != "SHA1" || q.Get("digits") != "6" || q.Get("period") != "30" || len(q) != 5 {
		t.Fatalf("otpauth link: %s", u)
	}
}

// Recovery codes carry 80 bits (п.9), are shown in groups and are accepted
// in any case and with or without separators; the stored digest is SHA-256
// of the 80 bits, never the code.
func TestRecoveryCodes(t *testing.T) {
	codes, digests, err := newRecoveryCodes()
	if err != nil {
		t.Fatal(err)
	}
	if len(codes) != 10 || len(digests) != 10 {
		t.Fatalf("%d codes, %d digests", len(codes), len(digests))
	}
	seen := map[string]bool{}
	for i, code := range codes {
		if len(code) != 19 || strings.Count(code, "-") != 3 || seen[code] {
			t.Fatalf("code %q", code)
		}
		seen[code] = true
		for _, typed := range []string{code, strings.ToUpper(code), strings.ReplaceAll(code, "-", ""), " " + strings.ReplaceAll(code, "-", " ") + " "} {
			d, ok := recoveryDigest(typed)
			if !ok || string(d) != string(digests[i]) {
				t.Fatalf("%q does not give the digest of %q", typed, code)
			}
		}
		if strings.Contains(string(digests[i]), code) || len(digests[i]) != 32 {
			t.Fatal("digest")
		}
	}
	for _, bad := range []string{"", "abcd", "abcd-efgh-ijkl-mnop-q", "abcd-efgh-ijkl-mno1", "аbcd-efgh-ijkl-mnop"} {
		if _, ok := recoveryDigest(bad); ok {
			t.Errorf("%q accepted", bad)
		}
	}
}
