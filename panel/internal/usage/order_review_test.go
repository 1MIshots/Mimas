package usage

import (
	"fmt"
	"slices"
	"testing"
)

// Codex review of the chain #28-#33: the concurrent ledger test catches a
// missing sort only when the map happens to put the held right late, so it
// is not deterministic. The order itself is checked here without a
// database: fifty rights in the random order of a map come out sorted only
// by chance about once in 50! runs, and the check runs 20 times.
func TestLedgerRowsAreLockedInSortedOrder(t *testing.T) {
	totals := map[string]counters{}
	for i := range 50 {
		totals[fmt.Sprintf("%08x-0000-4000-8000-000000000000", 50-i)] = counters{1, 1}
	}
	for range 20 {
		order := lockOrder(totals)
		if len(order) != len(totals) || !slices.IsSorted(order) {
			t.Fatalf("lock order: %v", order)
		}
	}
}
