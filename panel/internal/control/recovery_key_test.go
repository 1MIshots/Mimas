package control

import (
	"crypto/ed25519"
	"encoding/base64"
	"io"
	"log/slog"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/epochadvance"
)

// Every node receives the recovery public key and the panel_id when it
// enrolls (ADR-0024 п. 4): later it verifies an EpochAdvance with the key it
// pinned then, never with a key the panel sends afterwards. panel_id is the
// fingerprint of the node CA (plan of step 9, Т1), which a restore keeps.
func TestEnrollmentCarriesRecoveryKeyAndPanelID(t *testing.T) {
	e := newEnv(t)
	token, _, err := e.store.IssueEnrollmentToken(testCtx(t), e.node("node-a"), time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	_, csr := nodeKey(t)
	status, out := e.post(e.client(nil, 0), "/v1/enroll", map[string]string{"token": token, "csr": base64.StdEncoding.EncodeToString(csr)})
	if status != 200 {
		t.Fatalf("enroll: %d %v", status, out)
	}
	if out["recovery_public_key"] != epochadvance.FormatPublicKey(e.recovery) {
		t.Fatalf("recovery_public_key %v", out["recovery_public_key"])
	}
	if out["panel_id"] != e.ca.Fingerprint() {
		t.Fatalf("panel_id %v, CA fingerprint %s", out["panel_id"], e.ca.Fingerprint())
	}
}

// A control endpoint without a valid recovery key is a programming error:
// it would enroll nodes that can never accept a new epoch.
func TestHandlerNeedsRecoveryKey(t *testing.T) {
	logger := slog.New(slog.NewTextHandler(io.Discard, nil))
	for name, key := range map[string]ed25519.PublicKey{"none": nil, "short": make(ed25519.PublicKey, 31)} {
		func() {
			defer func() {
				if recover() == nil {
					t.Errorf("%s: the handler was built", name)
				}
			}()
			NewHandler(Stores{RecoveryKey: key}, logger, DefaultTiming)
		}()
	}
}
