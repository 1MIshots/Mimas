package control

import (
	"fmt"
	"testing"

	"github.com/1mishots/mimas/panel/internal/usage"
)

// Codex review of the chain #28-#33 (2026-12-01), reproduction kept as is.
func TestCodexReviewPartialCollectionIsNotConfirmedZero(t *testing.T) {
	e := newEnv(t)
	var rights []string
	for i := 0; i < usage.MaxBatches+1; i++ {
		rights = append(rights, e.grant(fmt.Sprintf("review%d", i), "active", 1))
	}
	a := e.agent("review-node")
	if err := a.StartEngine("review-run", rights); err != nil {
		t.Fatal(err)
	}
	for _, id := range rights {
		a.Engine.Traffic(id, 1, 1)
	}
	if err := a.Collect(); err != nil {
		t.Fatal(err)
	}
	pending := a.Pending()
	last := pending[len(pending)-1].EntitlementID
	if _, err := a.Deliver(testCtx(t), nil); err != nil {
		t.Fatal(err)
	}
	if len(a.Pending()) != 1 {
		t.Fatalf("fixture pending=%d", len(a.Pending()))
	}
	r, err := usage.New(e.pool).Report(testCtx(t), last)
	if err != nil {
		t.Fatal(err)
	}
	t.Logf("first chunk acknowledged; one right still pending: state=%s up=%d down=%d", r.State, r.Up, r.Down)
	if r.State == usage.StateConfirmed && r.Up == 0 && r.Down == 0 {
		t.Fatal("pending usage is presented as a fresh confirmed zero")
	}
}
