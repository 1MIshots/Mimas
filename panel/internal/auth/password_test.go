package auth

import (
	"errors"
	"strings"
	"testing"
)

// Tests use a low iteration count for speed; the production value is checked
// on its own by TestProductionIterationsFollowOWASP.
var fast = Hasher{Iterations: 1000}

func TestPasswordHashVerifiesOnlyTheSamePassword(t *testing.T) {
	stored, err := fast.Hash("correct horse battery")
	if err != nil {
		t.Fatal(err)
	}
	if ok, err := fast.Verify(stored, "correct horse battery"); err != nil || !ok {
		t.Fatalf("right password: %v %v", ok, err)
	}
	for _, wrong := range []string{"correct horse batterY", "correct horse battery ", "", "correct horse batter"} {
		if ok, _ := fast.Verify(stored, wrong); ok {
			t.Fatalf("wrong password %q accepted", wrong)
		}
	}
}

func TestPasswordHashIsSaltedAndRecordsItsParameters(t *testing.T) {
	a, _ := fast.Hash("correct horse battery")
	b, _ := fast.Hash("correct horse battery")
	if a == b {
		t.Fatal("two hashes of one password are equal: no random salt")
	}
	if !strings.HasPrefix(a, "pbkdf2-sha256$1000$") {
		t.Fatalf("hash does not record algorithm and iterations: %s", a)
	}
	if strings.Contains(a, "correct horse battery") {
		t.Fatal("hash contains the password")
	}
	parts := strings.Split(a, "$")
	if len(parts) != 4 || len(parts[2]) < 22 || len(parts[3]) < 43 {
		t.Fatalf("salt or key too short: %s", a)
	}
	// Verification uses the stored parameters, not the verifier's own.
	if ok, _ := (Hasher{Iterations: DefaultIterations}).Verify(a, "correct horse battery"); !ok {
		t.Fatal("verify ignored the stored iteration count")
	}
}

func TestProductionIterationsFollowOWASP(t *testing.T) {
	if DefaultIterations < 600_000 {
		t.Fatalf("PBKDF2-HMAC-SHA256 iterations %d below the OWASP minimum 600000", DefaultIterations)
	}
	stored, err := Hasher{}.Hash("correct horse battery")
	if err != nil {
		t.Fatal(err)
	}
	if !strings.HasPrefix(stored, "pbkdf2-sha256$600000$") {
		t.Fatalf("zero Hasher does not use the production cost: %s", stored)
	}
}

func TestPasswordLengthPolicy(t *testing.T) {
	for _, p := range []string{"", "short", strings.Repeat("a", 14), strings.Repeat("я", 14), strings.Repeat("a", 1025)} {
		if _, err := fast.Hash(p); !errors.Is(err, ErrWeakPassword) {
			t.Fatalf("password of %d bytes: %v", len(p), err)
		}
	}
	for _, p := range []string{strings.Repeat("a", 15), strings.Repeat("я", 15), strings.Repeat("я", 512)} {
		if _, err := fast.Hash(p); err != nil {
			t.Fatalf("password of %d bytes refused: %v", len(p), err)
		}
	}
}

func TestVerifyRefusesMalformedOrAbusiveStoredHashes(t *testing.T) {
	for _, stored := range []string{
		"", "plain", "pbkdf2-sha256$1000$abc", "md5$1000$AAAA$AAAA",
		"pbkdf2-sha256$0$AAAAAAAAAAAAAAAAAAAAAA$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
		// An attacker who can write the table must not make a login burn the CPU.
		"pbkdf2-sha256$2000000000$AAAAAAAAAAAAAAAAAAAAAA$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
	} {
		if ok, err := fast.Verify(stored, "correct horse battery"); ok || err == nil {
			t.Fatalf("malformed hash %q: ok=%v err=%v", stored, ok, err)
		}
	}
}
