package control

import (
	"fmt"
	"testing"
)

// Codex review of the chain #28-#33 (2026-12-01), reproduction kept as is.
func TestCodexReviewLeaseRenewalOverOneBatch(t *testing.T) {
	e := newEnv(t)
	for i := 0; i < 257; i++ {
		e.grant(fmt.Sprintf("lease%d", i), "active", 1)
	}
	a := e.agent("lease-node")
	if err := a.Sync(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	denied, err := a.RenewLeases(testCtx(t))
	if err != nil {
		t.Fatalf("257 valid rights cannot renew leases: %v", err)
	}
	if len(denied) != 0 {
		t.Fatalf("unexpected denials: %v", denied)
	}
}
