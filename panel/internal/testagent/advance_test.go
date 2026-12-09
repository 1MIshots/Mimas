package testagent

import (
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/epochadvance"
)

// agentAt enrolls a test agent at epoch with a recovery key whose private
// half the test keeps.
func agentAt(t *testing.T, epoch int64) (*Agent, ed25519.PrivateKey) {
	t.Helper()
	public, private, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	srv, roots := enrollReply(t, func(r map[string]any) {
		r["recovery_public_key"] = epochadvance.FormatPublicKey(public)
		r["control_epoch"] = epoch
	})
	a, err := Enroll(context.Background(), strings.TrimPrefix(srv.URL, "https://"), roots, "token")
	if err != nil {
		t.Fatal(err)
	}
	return a, private
}

func signedAdvance(t *testing.T, key ed25519.PrivateKey, a *Agent, change func(*epochadvance.Advance)) string {
	t.Helper()
	now := time.Now().UTC()
	adv := epochadvance.Advance{Type: epochadvance.Type, PanelID: a.PanelID(), RestoreID: "01234567-89ab-cdef-0123-456789abcdef",
		BackupSHA256: strings.Repeat("d", 64), FromEpoch: a.Epoch(), ToEpoch: a.Epoch() + 4,
		IssuedAt: now.Format(epochadvance.TimeLayout), NotAfter: now.Add(time.Hour).Format(epochadvance.TimeLayout),
		Nonce: strings.Repeat("c", 32), Reason: "test"}
	change(&adv)
	signed, err := epochadvance.Sign(key, adv)
	if err != nil {
		t.Fatal(err)
	}
	return string(signed)
}

// The node takes a new control epoch only from an EpochAdvance signed with
// the key it pinned at enrollment, for its panel, in time, from exactly its
// own epoch (ADR-0024 п. 4). The format already requires to_epoch above
// from_epoch, so a lower or equal epoch never passes.
func TestAgentTakesOnlyItsOwnSignedAdvance(t *testing.T) {
	_, stranger, _ := ed25519.GenerateKey(rand.Reader)
	refused := map[string]func(*Agent, ed25519.PrivateKey) string{
		"another key": func(a *Agent, _ ed25519.PrivateKey) string {
			return signedAdvance(t, stranger, a, func(*epochadvance.Advance) {})
		},
		"another panel": func(a *Agent, key ed25519.PrivateKey) string {
			return signedAdvance(t, key, a, func(adv *epochadvance.Advance) { adv.PanelID = strings.Repeat("cd", 32) })
		},
		"from a lower epoch": func(a *Agent, key ed25519.PrivateKey) string {
			return signedAdvance(t, key, a, func(adv *epochadvance.Advance) { adv.FromEpoch, adv.ToEpoch = a.Epoch()-1, a.Epoch()+4 })
		},
		"to the node's own epoch": func(a *Agent, key ed25519.PrivateKey) string {
			return signedAdvance(t, key, a, func(adv *epochadvance.Advance) { adv.FromEpoch, adv.ToEpoch = a.Epoch()-1, a.Epoch() })
		},
		"to a lower epoch": func(a *Agent, key ed25519.PrivateKey) string {
			return signedAdvance(t, key, a, func(adv *epochadvance.Advance) { adv.FromEpoch, adv.ToEpoch = a.Epoch()-2, a.Epoch()-1 })
		},
		"from a higher epoch": func(a *Agent, key ed25519.PrivateKey) string {
			return signedAdvance(t, key, a, func(adv *epochadvance.Advance) { adv.FromEpoch, adv.ToEpoch = a.Epoch()+1, a.Epoch()+4 })
		},
		"not a signed file": func(*Agent, ed25519.PrivateKey) string { return `{"advance":"e30=","signature":"c2ln"}` },
	}
	for name, make := range refused {
		t.Run(name, func(t *testing.T) {
			a, key := agentAt(t, 3)
			if err := a.AdoptAdvance(make(a, key)); !errors.Is(err, ErrAdvanceRefused) {
				t.Fatalf("got %v", err)
			}
			if a.Epoch() != 3 {
				t.Fatalf("epoch %d", a.Epoch())
			}
		})
	}
	t.Run("expired on the node's clock", func(t *testing.T) {
		a, key := agentAt(t, 3)
		signed := signedAdvance(t, key, a, func(*epochadvance.Advance) {})
		a.SetClock(func() time.Time { return time.Now().Add(2 * time.Hour) })
		if err := a.AdoptAdvance(signed); !errors.Is(err, ErrAdvanceRefused) {
			t.Fatalf("got %v", err)
		}
		if a.Epoch() != 3 {
			t.Fatalf("epoch %d", a.Epoch())
		}
	})
	t.Run("accepted", func(t *testing.T) {
		a, key := agentAt(t, 3)
		signed := signedAdvance(t, key, a, func(*epochadvance.Advance) {})
		if err := a.AdoptAdvance(signed); err != nil {
			t.Fatal(err)
		}
		if a.Epoch() != 7 {
			t.Fatalf("epoch %d", a.Epoch())
		}
		// The same file again is from an epoch the node has left.
		if err := a.AdoptAdvance(signed); !errors.Is(err, ErrAdvanceRefused) {
			t.Fatalf("again: %v", err)
		}
		// Messages at the old epoch are refused from now on.
		if err := a.checkEpoch(3); !errors.Is(err, ErrEpochRefused) {
			t.Fatalf("old epoch: %v", err)
		}
	})
}
