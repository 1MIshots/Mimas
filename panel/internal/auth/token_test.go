package auth

import (
	"crypto/sha256"
	"strings"
	"testing"
)

func TestTokensAre256BitRandomWithAKindPrefix(t *testing.T) {
	seen := map[string]bool{}
	for _, kind := range []Kind{KindSetup, KindSession, KindAPI} {
		for range 50 {
			token, err := newToken(kind)
			if err != nil {
				t.Fatal(err)
			}
			if !strings.HasPrefix(token, string(kind)) || len(token) != len(kind)+43 {
				t.Fatalf("token %q has no %q prefix or is not 256 bits", token, kind)
			}
			if seen[token] {
				t.Fatal("repeated token")
			}
			seen[token] = true
			if got, ok := kindOf(token); !ok || got != kind {
				t.Fatalf("kind of %q: %v %v", token, got, ok)
			}
		}
	}
}

func TestMalformedTokensHaveNoKind(t *testing.T) {
	good, _ := newToken(KindAPI)
	for _, token := range []string{"", "mimas_api_", good[:len(good)-1], good + "A", "mimas_xyz_" + good[len(KindAPI):],
		good[:len(good)-1] + "*", strings.ToUpper(good[:10]) + good[10:]} {
		if _, ok := kindOf(token); ok {
			t.Fatalf("malformed token %q accepted", token)
		}
	}
}

func TestTokenDigestIsSHA256OfTheWholeToken(t *testing.T) {
	token, _ := newToken(KindSession)
	want := sha256.Sum256([]byte(token))
	if got := digest(token); string(got) != string(want[:]) {
		t.Fatal("digest is not SHA-256 of the token")
	}
}
