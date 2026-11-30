package commands

import (
	"bytes"
	"encoding/json"
	"errors"
	"testing"
)

// The canonical payload bytes are what is stored, hashed and sent: encoding
// them again in a reply, as the control endpoint and the API do, must not
// change a byte (Codex review of PR #25).
func TestCanonicalPayloadSurvivesEncodingUnchanged(t *testing.T) {
	escape := string([]byte{'\\', 'u'}) // keeps JSON escapes literal in this source
	payloads := []string{
		`{"message":"<tag>&value>"}`,
		`{ "spaced" : [ 1 , 2 ] }`,
		`{"text":"Привет, 世界 🙂"}`,
		`{"escaped":"quote \" backslash \\ ` + escape + `00e9 ` + escape + `003c tab\t"}`,
		`{"nested":{"list":[1,2.5,true,null,{"deep":["<a>"]}],"empty":{}}}`,
		"{\"separator\":\"line paragraph \"}",
	}
	for _, p := range payloads {
		canonical, err := Canonical(json.RawMessage(p))
		if err != nil {
			t.Fatalf("%s: %v", p, err)
		}
		again, err := Canonical(canonical)
		if err != nil || !bytes.Equal(again, canonical) {
			t.Fatalf("canonical form of %s is not stable: %s then %s", p, canonical, again)
		}
		var wire bytes.Buffer
		encoder := json.NewEncoder(&wire)
		encoder.SetEscapeHTML(false)
		if err := encoder.Encode(map[string]any{"payload": json.RawMessage(canonical)}); err != nil {
			t.Fatal(err)
		}
		var decoded struct {
			Payload json.RawMessage `json:"payload"`
		}
		if err := json.Unmarshal(wire.Bytes(), &decoded); err != nil {
			t.Fatal(err)
		}
		if !bytes.Equal(decoded.Payload, canonical) || Checksum(decoded.Payload) != Checksum(canonical) {
			t.Fatalf("payload changed on the wire: %s became %s", canonical, decoded.Payload)
		}
		// The meaning is the payload's own.
		var before, after any
		_ = json.Unmarshal([]byte(p), &before)
		_ = json.Unmarshal(canonical, &after)
		if b1, _ := json.Marshal(before); !bytes.Equal(b1, mustMarshal(t, after)) {
			t.Fatalf("canonical form changed the value of %s", p)
		}
	}
}

func TestCanonicalPayloadRefusesInvalidUTF8(t *testing.T) {
	if _, err := Canonical([]byte{'{', '"', 'a', '"', ':', '"', 0xff, '"', '}'}); !errors.Is(err, ErrInvalid) {
		t.Fatalf("invalid UTF-8 payload: %v", err)
	}
}

func mustMarshal(t *testing.T, v any) []byte {
	t.Helper()
	b, err := json.Marshal(v)
	if err != nil {
		t.Fatal(err)
	}
	return b
}
