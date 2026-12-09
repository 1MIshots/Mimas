package epochadvance

import (
	"bytes"
	"crypto/ed25519"
	"encoding/base64"
	"encoding/json"
	"errors"
	"strings"
	"testing"
	"time"
)

var (
	testSeed = bytes.Repeat([]byte{7}, ed25519.SeedSize)
	testKey  = ed25519.NewKeyFromSeed(testSeed)
	testNow  = time.Date(2026, 12, 9, 10, 0, 0, 0, time.UTC)
)

func testAdvance() Advance {
	return Advance{
		Type:         Type,
		PanelID:      strings.Repeat("ab", 32),
		RestoreID:    "0b7c3a52-1f2e-4d6a-9c1b-2e3f4a5b6c7d",
		BackupSHA256: strings.Repeat("cd", 32),
		FromEpoch:    3,
		ToEpoch:      5,
		IssuedAt:     "2026-12-09T09:00:00Z",
		NotAfter:     "2026-12-10T09:00:00Z",
		Nonce:        strings.Repeat("0f", 16),
		Reason:       "restore from the copy of 2026-12-08 <after> & \"disk\" loss",
	}
}

// The signed bytes are fixed: keys in alphabetical order, no spaces, UTF-8
// without HTML escaping (ADR-0024 п. 4). A change here breaks every node.
func TestCanonicalBytesAreFixed(t *testing.T) {
	got, err := testAdvance().Canonical()
	if err != nil {
		t.Fatal(err)
	}
	want := `{"backup_sha256":"` + strings.Repeat("cd", 32) + `","from_epoch":3,"issued_at":"2026-12-09T09:00:00Z",` +
		`"nonce":"` + strings.Repeat("0f", 16) + `","not_after":"2026-12-10T09:00:00Z","panel_id":"` + strings.Repeat("ab", 32) +
		`","reason":"restore from the copy of 2026-12-08 <after> & \"disk\" loss",` +
		`"restore_id":"0b7c3a52-1f2e-4d6a-9c1b-2e3f4a5b6c7d","to_epoch":5,"type":"mimas.epoch_advance.v1"}`
	if string(got) != want {
		t.Fatalf("canonical bytes:\n got %s\nwant %s", got, want)
	}
}

// The signature covers the domain label and the canonical bytes, nothing else.
func TestSignatureCoversDomainLabel(t *testing.T) {
	signed, err := Sign(testKey, testAdvance())
	if err != nil {
		t.Fatal(err)
	}
	env := envelopeOf(t, signed)
	payload, _ := base64.StdEncoding.DecodeString(env.Advance)
	signature, _ := base64.StdEncoding.DecodeString(env.Signature)
	if !ed25519.Verify(testKey.Public().(ed25519.PublicKey), append([]byte(Domain), payload...), signature) {
		t.Fatal("the signature is not over the domain label and the canonical bytes")
	}
	if ed25519.Verify(testKey.Public().(ed25519.PublicKey), payload, signature) {
		t.Fatal("the signature verifies without the domain label")
	}
	if Domain != "mimas-epoch-advance-v1\n" {
		t.Fatalf("domain label %q", Domain)
	}
}

func TestVerifyAcceptsSignedAdvance(t *testing.T) {
	signed, err := Sign(testKey, testAdvance())
	if err != nil {
		t.Fatal(err)
	}
	got, err := Verify(testKey.Public().(ed25519.PublicKey), signed, testNow)
	if err != nil {
		t.Fatal(err)
	}
	if got != testAdvance() {
		t.Fatalf("verified %+v", got)
	}
	// A trailing newline (a file saved by an editor) is allowed.
	if _, err := Verify(testKey.Public().(ed25519.PublicKey), append(signed, '\n'), testNow); err != nil {
		t.Fatal(err)
	}
}

func TestVerifyRefusesChangedSignatureOrKey(t *testing.T) {
	signed, err := Sign(testKey, testAdvance())
	if err != nil {
		t.Fatal(err)
	}
	pub := testKey.Public().(ed25519.PublicKey)
	other := ed25519.NewKeyFromSeed(bytes.Repeat([]byte{8}, ed25519.SeedSize))
	if _, err := Verify(other.Public().(ed25519.PublicKey), signed, testNow); !errors.Is(err, ErrSignature) {
		t.Fatalf("another key: %v", err)
	}
	// One changed byte of the signed advance.
	env := envelopeOf(t, signed)
	payload, _ := base64.StdEncoding.DecodeString(env.Advance)
	changed := bytes.Replace(payload, []byte(`"to_epoch":5`), []byte(`"to_epoch":6`), 1)
	env.Advance = base64.StdEncoding.EncodeToString(changed)
	if _, err := Verify(pub, marshalEnvelope(t, env), testNow); !errors.Is(err, ErrSignature) {
		t.Fatalf("changed advance: %v", err)
	}
	// One changed byte of the signature.
	env = envelopeOf(t, signed)
	signature, _ := base64.StdEncoding.DecodeString(env.Signature)
	signature[0] ^= 1
	env.Signature = base64.StdEncoding.EncodeToString(signature)
	if _, err := Verify(pub, marshalEnvelope(t, env), testNow); !errors.Is(err, ErrSignature) {
		t.Fatalf("changed signature: %v", err)
	}
	// Signed without the domain label: a signature from another context.
	env = envelopeOf(t, signed)
	env.Signature = base64.StdEncoding.EncodeToString(ed25519.Sign(testKey, payload))
	if _, err := Verify(pub, marshalEnvelope(t, env), testNow); !errors.Is(err, ErrSignature) {
		t.Fatalf("no domain label: %v", err)
	}
	// Signed with another domain label.
	env.Signature = base64.StdEncoding.EncodeToString(ed25519.Sign(testKey, append([]byte("mimas-epoch-advance-v2\n"), payload...)))
	if _, err := Verify(pub, marshalEnvelope(t, env), testNow); !errors.Is(err, ErrSignature) {
		t.Fatalf("another domain label: %v", err)
	}
}

// signRaw signs payload bytes as they are, so a test can present a properly
// signed advance that is not in canonical form.
func signRaw(t *testing.T, payload []byte) []byte {
	t.Helper()
	return marshalEnvelope(t, envelope{
		Advance:   base64.StdEncoding.EncodeToString(payload),
		Signature: base64.StdEncoding.EncodeToString(ed25519.Sign(testKey, append([]byte(Domain), payload...))),
	})
}

// Even with a valid signature, only the canonical form is accepted: a
// duplicate, unknown, missing or differently written field could be read
// differently by another parser.
func TestVerifyRefusesNonCanonicalAdvance(t *testing.T) {
	canonical, err := testAdvance().Canonical()
	if err != nil {
		t.Fatal(err)
	}
	pub := testKey.Public().(ed25519.PublicKey)
	cases := map[string][]byte{
		"duplicate field": bytes.Replace(canonical, []byte(`{"backup_sha256"`), []byte(`{"to_epoch":9,"backup_sha256"`), 1),
		"unknown field":   bytes.Replace(canonical, []byte(`{"backup_sha256"`), []byte(`{"aaa":1,"backup_sha256"`), 1),
		"missing field":   bytes.Replace(canonical, []byte(`"from_epoch":3,`), nil, 1),
		"spaces":          bytes.Replace(canonical, []byte(`,"from_epoch"`), []byte(`, "from_epoch"`), 1),
		"field case":      bytes.Replace(canonical, []byte(`"to_epoch"`), []byte(`"To_epoch"`), 1),
		"key order":       bytes.Replace(bytes.Replace(canonical, []byte(`"from_epoch":3,`), nil, 1), []byte(`{`), []byte(`{"from_epoch":3,`), 1),
		"escaped html":    bytes.Replace(canonical, []byte(`<after>`), []byte(`\`+"u003cafter>"), 1),
		"trailing data":   append(append([]byte{}, canonical...), []byte(`{}`)...),
		"number form":     bytes.Replace(canonical, []byte(`"to_epoch":5`), []byte(`"to_epoch":5.0`), 1),
	}
	for name, payload := range cases {
		if _, err := Verify(pub, signRaw(t, payload), testNow); !errors.Is(err, ErrFormat) {
			t.Errorf("%s: %v", name, err)
		}
	}
	if _, err := Verify(pub, signRaw(t, canonical), testNow); err != nil {
		t.Fatalf("the canonical form itself: %v", err)
	}
}

func TestVerifyRefusesBadEnvelope(t *testing.T) {
	signed, err := Sign(testKey, testAdvance())
	if err != nil {
		t.Fatal(err)
	}
	pub := testKey.Public().(ed25519.PublicKey)
	env := envelopeOf(t, signed)
	cases := map[string][]byte{
		"not json":         []byte("advance"),
		"extra field":      bytes.Replace(signed, []byte(`{"advance"`), []byte(`{"x":"","advance"`), 1),
		"duplicate field":  bytes.Replace(signed, []byte(`{"advance"`), []byte(`{"signature":"","advance"`), 1),
		"two newlines":     append(append([]byte{}, signed...), '\n', '\n'),
		"short signature":  marshalEnvelope(t, envelope{Advance: env.Advance, Signature: base64.StdEncoding.EncodeToString(make([]byte, 63))}),
		"bad base64":       marshalEnvelope(t, envelope{Advance: env.Advance + "!", Signature: env.Signature}),
		"spaces in object": bytes.Replace(signed, []byte(`","signature"`), []byte(`", "signature"`), 1),
	}
	// The same signature bytes written with other unused bits of the last
	// base64 character: Go's decoder accepts it, the signed file would no
	// longer be unique.
	last := env.Signature[len(env.Signature)-3]
	other := strings.IndexByte(base64Alphabet, last) ^ 1
	malleable := env.Signature[:len(env.Signature)-3] + string(base64Alphabet[other]) + "=="
	if decoded, err := base64.StdEncoding.DecodeString(malleable); err != nil || base64.StdEncoding.EncodeToString(decoded) != env.Signature {
		t.Fatalf("the test did not build an equivalent signature: %v", err)
	}
	cases["non-canonical base64"] = marshalEnvelope(t, envelope{Advance: env.Advance, Signature: malleable})
	for name, input := range cases {
		if _, err := Verify(pub, input, testNow); !errors.Is(err, ErrFormat) {
			t.Errorf("%s: %v", name, err)
		}
	}
	// A large file is refused before it is parsed.
	large := append(append([]byte{}, signed...), bytes.Repeat([]byte(" "), MaxSize)...)
	if _, err := Verify(pub, large, testNow); !errors.Is(err, ErrFormat) || !strings.Contains(err.Error(), "larger than") {
		t.Errorf("too large: %v", err)
	}
}

const base64Alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"

// Every field has a fixed form; Sign refuses what Verify would refuse, so the
// tool cannot produce a file that no node accepts.
func TestFieldsAreChecked(t *testing.T) {
	cases := map[string]func(*Advance){
		"type":                  func(a *Advance) { a.Type = "mimas.epoch_advance.v2" },
		"panel_id length":       func(a *Advance) { a.PanelID = strings.Repeat("ab", 31) },
		"panel_id upper case":   func(a *Advance) { a.PanelID = strings.Repeat("AB", 32) },
		"restore_id":            func(a *Advance) { a.RestoreID = "0b7c3a52-1f2e-4d6a-9c1b-2e3f4a5b6c7" },
		"restore_id upper case": func(a *Advance) { a.RestoreID = strings.ToUpper(a.RestoreID) },
		"backup_sha256":         func(a *Advance) { a.BackupSHA256 = "cd" },
		"from_epoch":            func(a *Advance) { a.FromEpoch = 0 },
		"to_epoch equal":        func(a *Advance) { a.ToEpoch = a.FromEpoch },
		"to_epoch lower":        func(a *Advance) { a.ToEpoch = a.FromEpoch - 1 },
		"issued_at zone":        func(a *Advance) { a.IssuedAt = "2026-12-09T12:00:00+03:00" },
		"issued_at fraction":    func(a *Advance) { a.IssuedAt = "2026-12-09T09:00:00.5Z" },
		"not_after before":      func(a *Advance) { a.NotAfter = a.IssuedAt },
		"not_after too far":     func(a *Advance) { a.NotAfter = "2026-12-10T09:00:01Z" },
		"nonce length":          func(a *Advance) { a.Nonce = strings.Repeat("0f", 15) },
		"nonce upper case":      func(a *Advance) { a.Nonce = strings.Repeat("0F", 16) },
		"reason empty":          func(a *Advance) { a.Reason = "" },
		"reason too long":       func(a *Advance) { a.Reason = strings.Repeat("я", MaxReason/2+1) },
		"reason control":        func(a *Advance) { a.Reason = "two\nlines" },
		"reason invalid utf-8":  func(a *Advance) { a.Reason = "bad \xff" },
	}
	for name, change := range cases {
		a := testAdvance()
		change(&a)
		if _, err := a.Canonical(); !errors.Is(err, ErrFormat) {
			t.Errorf("%s: Canonical: %v", name, err)
		}
		if _, err := Sign(testKey, a); !errors.Is(err, ErrFormat) {
			t.Errorf("%s: Sign: %v", name, err)
		}
	}
	// The longest allowed values are accepted.
	a := testAdvance()
	a.NotAfter = "2026-12-10T09:00:00Z"
	a.Reason = strings.Repeat("я", MaxReason/2)
	if _, err := a.Canonical(); err != nil {
		t.Fatal(err)
	}
}

// A field check also applies to an advance signed by someone else (an older
// or broken tool): Verify does not trust the signer to have checked.
func TestVerifyChecksFieldsOfSignedAdvance(t *testing.T) {
	a := testAdvance()
	a.ToEpoch = a.FromEpoch
	payload, err := encode(a)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := Verify(testKey.Public().(ed25519.PublicKey), signRaw(t, payload), testNow); !errors.Is(err, ErrFormat) {
		t.Fatalf("to_epoch not above from_epoch: %v", err)
	}
}

func TestVerifyChecksTime(t *testing.T) {
	signed, err := Sign(testKey, testAdvance())
	if err != nil {
		t.Fatal(err)
	}
	pub := testKey.Public().(ed25519.PublicKey)
	for name, at := range map[string]time.Time{
		"after not_after": time.Date(2026, 12, 10, 9, 0, 1, 0, time.UTC),
	} {
		if _, err := Verify(pub, signed, at); !errors.Is(err, ErrExpired) {
			t.Errorf("%s: %v", name, err)
		}
	}
	if _, err := Verify(pub, signed, time.Date(2026, 12, 9, 8, 54, 59, 0, time.UTC)); !errors.Is(err, ErrNotYetValid) {
		t.Errorf("more than the allowed skew before issued_at: %v", err)
	}
	for name, at := range map[string]time.Time{
		"at not_after":            time.Date(2026, 12, 10, 9, 0, 0, 0, time.UTC),
		"within the skew":         time.Date(2026, 12, 9, 8, 55, 0, 0, time.UTC),
		"local time zone of now":  time.Date(2026, 12, 9, 13, 0, 0, 0, time.FixedZone("MSK", 3*3600)),
		"at issued_at":            time.Date(2026, 12, 9, 9, 0, 0, 0, time.UTC),
		"one second before limit": time.Date(2026, 12, 10, 8, 59, 59, 0, time.UTC),
	} {
		if _, err := Verify(pub, signed, at); err != nil {
			t.Errorf("%s: %v", name, err)
		}
	}
}

func TestPublicKeyText(t *testing.T) {
	pub := testKey.Public().(ed25519.PublicKey)
	text := FormatPublicKey(pub)
	if !strings.HasPrefix(text, "mimas-recovery-v1:") {
		t.Fatalf("public key text %q", text)
	}
	got, err := ParsePublicKey(text)
	if err != nil || !got.Equal(pub) {
		t.Fatalf("parse: %v", err)
	}
	if got, err := ParsePublicKey(text + "\n"); err != nil || !got.Equal(pub) {
		t.Fatalf("trailing newline: %v", err)
	}
	for name, bad := range map[string]string{
		"no prefix":     strings.TrimPrefix(text, "mimas-recovery-v1:"),
		"other prefix":  strings.Replace(text, "v1", "v2", 1),
		"short key":     "mimas-recovery-v1:" + base64.StdEncoding.EncodeToString(make([]byte, 31)),
		"long key":      "mimas-recovery-v1:" + base64.StdEncoding.EncodeToString(make([]byte, 33)),
		"bad base64":    text + "!",
		"two keys":      text + "\n" + text,
		"empty":         "",
		"inner space":   strings.Replace(text, ":", ": ", 1),
		"release key":   "MCowBQYDK2VwAyEA" + strings.Repeat("A", 43) + "=",
		"private value": "mimas-recovery-v1:" + base64.StdEncoding.EncodeToString(testKey),
	} {
		if _, err := ParsePublicKey(bad); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
}

func envelopeOf(t *testing.T, signed []byte) envelope {
	t.Helper()
	var env envelope
	if err := json.Unmarshal(signed, &env); err != nil {
		t.Fatal(err)
	}
	return env
}

func marshalEnvelope(t *testing.T, env envelope) []byte {
	t.Helper()
	b, err := json.Marshal(env)
	if err != nil {
		t.Fatal(err)
	}
	return b
}
