// Package epochadvance is the signed EpochAdvance of ADR-0024 п. 4: the only
// way to raise the control epoch after a restore. The administrator signs it
// offline (mimas-recovery); the panel and every node verify it with the
// recovery public key. The panel holds no private key, so it cannot raise the
// epoch by itself.
//
// The signed bytes are the canonical JSON of Advance (keys in alphabetical
// order, no spaces, UTF-8 without HTML escaping) after the domain label
// Domain, so a signature made for another purpose never verifies here. Only
// the canonical form is accepted: a duplicate, unknown or differently written
// field is refused even under a valid signature, so no two parsers can read
// one signed file differently.
//
// Verify checks the signature, the form of every field and the validity
// period. Whether the advance fits a particular panel or node (panel_id,
// restore_id, backup_sha256, from_epoch, the one-time nonce) is checked by the
// caller, which knows those values.
package epochadvance

import (
	"bytes"
	"crypto/ed25519"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"
)

const (
	// Type names the format inside the signed bytes.
	Type = "mimas.epoch_advance.v1"
	// Domain precedes the canonical bytes in the signed message.
	Domain = "mimas-epoch-advance-v1\n"
	// MaxSize bounds a signed file.
	MaxSize = 4096
	// MaxReason bounds the reason in bytes.
	MaxReason = 500
	// MaxValidity is the longest validity period (owner decision В18-а).
	MaxValidity = 24 * time.Hour
	// Skew is how far a verifier's clock may lag behind the signer's.
	Skew = 5 * time.Minute
	// TimeLayout is the only accepted form of issued_at and not_after.
	TimeLayout = "2006-01-02T15:04:05Z"

	publicKeyPrefix = "mimas-recovery-v1:"
)

var (
	// ErrFormat: not a well-formed signed advance in canonical form.
	ErrFormat = errors.New("epoch advance: malformed")
	// ErrSignature: the signature does not verify with the recovery key.
	ErrSignature = errors.New("epoch advance: signature does not verify with the recovery key")
	// ErrExpired: now is after not_after.
	ErrExpired = errors.New("epoch advance: expired")
	// ErrNotYetValid: now is before issued_at by more than Skew.
	ErrNotYetValid = errors.New("epoch advance: not yet valid")

	hex64 = regexp.MustCompile(`^[0-9a-f]{64}$`)
	hex32 = regexp.MustCompile(`^[0-9a-f]{32}$`)
	uuid  = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
)

// Advance is the signed content. The fields are declared in alphabetical
// order of their JSON names: encoding/json writes them in this order, which
// makes the encoding canonical.
type Advance struct {
	BackupSHA256 string `json:"backup_sha256"`
	FromEpoch    int64  `json:"from_epoch"`
	IssuedAt     string `json:"issued_at"`
	Nonce        string `json:"nonce"`
	NotAfter     string `json:"not_after"`
	PanelID      string `json:"panel_id"`
	Reason       string `json:"reason"`
	RestoreID    string `json:"restore_id"`
	ToEpoch      int64  `json:"to_epoch"`
	Type         string `json:"type"`
}

// envelope is the signed file: the canonical bytes and the signature, both
// in standard base64, so the signed bytes travel unchanged.
type envelope struct {
	Advance   string `json:"advance"`
	Signature string `json:"signature"`
}

// Canonical checks every field and returns the canonical bytes.
func (a Advance) Canonical() ([]byte, error) {
	if err := a.check(); err != nil {
		return nil, err
	}
	return encode(a)
}

func encode(value any) ([]byte, error) {
	var buf bytes.Buffer
	encoder := json.NewEncoder(&buf)
	encoder.SetEscapeHTML(false)
	if err := encoder.Encode(value); err != nil {
		return nil, err
	}
	return bytes.TrimSuffix(buf.Bytes(), []byte("\n")), nil
}

func (a Advance) check() error {
	issued, issuedOK := parseTime(a.IssuedAt)
	notAfter, notAfterOK := parseTime(a.NotAfter)
	switch {
	case a.Type != Type:
		return fmt.Errorf("%w: type must be %s", ErrFormat, Type)
	case !hex64.MatchString(a.PanelID):
		return fmt.Errorf("%w: panel_id must be 64 lower-case hex digits", ErrFormat)
	case !uuid.MatchString(a.RestoreID):
		return fmt.Errorf("%w: restore_id must be a lower-case UUID", ErrFormat)
	case !hex64.MatchString(a.BackupSHA256):
		return fmt.Errorf("%w: backup_sha256 must be 64 lower-case hex digits", ErrFormat)
	case a.FromEpoch < 1:
		return fmt.Errorf("%w: from_epoch must be positive", ErrFormat)
	case a.ToEpoch <= a.FromEpoch:
		return fmt.Errorf("%w: to_epoch must be above from_epoch", ErrFormat)
	case !issuedOK || !notAfterOK:
		return fmt.Errorf("%w: issued_at and not_after must be UTC times like %s", ErrFormat, TimeLayout)
	case !notAfter.After(issued) || notAfter.Sub(issued) > MaxValidity:
		return fmt.Errorf("%w: not_after must be after issued_at and at most %s later", ErrFormat, MaxValidity)
	case !hex32.MatchString(a.Nonce):
		return fmt.Errorf("%w: nonce must be 32 lower-case hex digits", ErrFormat)
	case !reasonValid(a.Reason):
		return fmt.Errorf("%w: reason must be 1-%d bytes of UTF-8 text on one line", ErrFormat, MaxReason)
	}
	return nil
}

func parseTime(value string) (time.Time, bool) {
	t, err := time.Parse(TimeLayout, value)
	return t, err == nil && t.Format(TimeLayout) == value
}

func reasonValid(reason string) bool {
	if reason == "" || len(reason) > MaxReason || !utf8.ValidString(reason) {
		return false
	}
	return !strings.ContainsFunc(reason, unicode.IsControl)
}

// Sign returns the signed file for a.
func Sign(key ed25519.PrivateKey, a Advance) ([]byte, error) {
	payload, err := a.Canonical()
	if err != nil {
		return nil, err
	}
	return encode(envelope{
		Advance:   base64.StdEncoding.EncodeToString(payload),
		Signature: base64.StdEncoding.EncodeToString(ed25519.Sign(key, append([]byte(Domain), payload...))),
	})
}

// Verify checks a signed file with the recovery public key at time now and
// returns the advance.
func Verify(key ed25519.PublicKey, signed []byte, now time.Time) (Advance, error) {
	if len(signed) > MaxSize {
		return Advance{}, fmt.Errorf("%w: larger than %d bytes", ErrFormat, MaxSize)
	}
	var env envelope
	if !strict(bytes.TrimSuffix(signed, []byte("\n")), &env) {
		return Advance{}, fmt.Errorf("%w: not a signed epoch advance", ErrFormat)
	}
	payload, payloadOK := decodeBase64(env.Advance)
	signature, signatureOK := decodeBase64(env.Signature)
	if !payloadOK || !signatureOK || len(signature) != ed25519.SignatureSize {
		return Advance{}, fmt.Errorf("%w: advance and signature must be standard base64", ErrFormat)
	}
	if len(key) != ed25519.PublicKeySize || !ed25519.Verify(key, append([]byte(Domain), payload...), signature) {
		return Advance{}, ErrSignature
	}
	var a Advance
	if !strict(payload, &a) {
		return Advance{}, fmt.Errorf("%w: the signed advance is not in canonical form", ErrFormat)
	}
	if err := a.check(); err != nil {
		return Advance{}, err
	}
	issued, _ := parseTime(a.IssuedAt)
	notAfter, _ := parseTime(a.NotAfter)
	switch {
	case now.After(notAfter):
		return Advance{}, fmt.Errorf("%w: not_after %s", ErrExpired, a.NotAfter)
	case now.Before(issued.Add(-Skew)):
		return Advance{}, fmt.Errorf("%w: issued_at %s", ErrNotYetValid, a.IssuedAt)
	}
	return a, nil
}

// strict decodes data into value and accepts it only if data is exactly the
// canonical encoding of the result: this refuses unknown, duplicate,
// missing, reordered and differently written fields, spaces and trailing data.
func strict(data []byte, value any) bool {
	if json.Unmarshal(data, value) != nil {
		return false
	}
	again, err := encode(value)
	return err == nil && bytes.Equal(again, data)
}

func decodeBase64(value string) ([]byte, bool) {
	decoded, err := base64.StdEncoding.DecodeString(value)
	return decoded, err == nil && base64.StdEncoding.EncodeToString(decoded) == value
}

// FormatPublicKey returns the text form of a recovery public key.
func FormatPublicKey(key ed25519.PublicKey) string {
	return publicKeyPrefix + base64.StdEncoding.EncodeToString(key)
}

// ParsePublicKey reads the text form of a recovery public key; one trailing
// line end is allowed (a file saved by an editor).
func ParsePublicKey(text string) (ed25519.PublicKey, error) {
	text = strings.TrimSuffix(strings.TrimSuffix(text, "\n"), "\r")
	encoded, ok := strings.CutPrefix(text, publicKeyPrefix)
	if !ok {
		return nil, fmt.Errorf("%w: a recovery public key starts with %s", ErrFormat, publicKeyPrefix)
	}
	key, ok := decodeBase64(encoded)
	if !ok || len(key) != ed25519.PublicKeySize {
		return nil, fmt.Errorf("%w: a recovery public key is %d bytes in standard base64", ErrFormat, ed25519.PublicKeySize)
	}
	return ed25519.PublicKey(key), nil
}
