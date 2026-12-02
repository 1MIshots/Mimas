package access

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"testing"
	"time"
)

// ADR-0020: the canonical bytes are written out here by hand, not produced
// by the code under test, so that the panel and the test agent (which share
// this package) cannot drift together.

const (
	idA  = "00000000-0000-4000-8000-00000000000a"
	idB  = "00000000-0000-4000-8000-00000000000b"
	user = "00000000-0000-4000-8000-0000000000aa"
)

func ptr[T any](v T) *T { return &v }

func TestCanonicalBytesAndHashAreFixed(t *testing.T) {
	until := time.Date(2027, 1, 2, 3, 4, 5, 6_789_000, time.FixedZone("x", 3*3600))
	s, err := FromEntries([]Entry{
		NewEntry(idB, user, 3, nil, nil),
		NewEntry(idA, user, 12, &until, ptr(int64(1)<<40)),
	})
	if err != nil {
		t.Fatal(err)
	}
	want := `{"entitlement_id":"` + idA + `","user_id":"` + user + `","version":12,"valid_until":"2027-01-02T00:04:05.006789Z","quota_bytes":1099511627776}` + "\n" +
		`{"entitlement_id":"` + idB + `","user_id":"` + user + `","version":3,"valid_until":null,"quota_bytes":null}` + "\n"
	if got := string(s.Canonical()); got != want {
		t.Fatalf("canonical bytes\n got %q\nwant %q", got, want)
	}
	sum := sha256.Sum256([]byte(want))
	if s.Hash() != hex.EncodeToString(sum[:]) {
		t.Fatalf("hash %s", s.Hash())
	}
	empty := sha256.Sum256(nil)
	if (Set{}).Hash() != hex.EncodeToString(empty[:]) {
		t.Fatal("empty set hash")
	}
}

func TestApplyChangesACopyAndRefusesDivergence(t *testing.T) {
	base, _ := FromEntries([]Entry{NewEntry(idA, user, 1, nil, nil)})
	next, err := base.Apply([]Op{{Op: OpPut, Entry: ptr(NewEntry(idB, user, 1, nil, nil))}, {Op: OpRemove, EntitlementID: idA}})
	if err != nil {
		t.Fatal(err)
	}
	if _, ok := next[idB]; !ok || len(next) != 1 {
		t.Fatalf("applied: %v", next)
	}
	if _, ok := base[idA]; !ok || len(base) != 1 {
		t.Fatal("Apply changed its receiver")
	}
	for name, ops := range map[string][]Op{
		"remove of an absent entry": {{Op: OpRemove, EntitlementID: idB}},
		"put of an unchanged entry": {{Op: OpPut, Entry: ptr(NewEntry(idA, user, 1, nil, nil))}},
		"unknown op":                {{Op: "merge", EntitlementID: idA}},
		"put without an entry":      {{Op: OpPut}},
		"remove with an entry":      {{Op: OpRemove, EntitlementID: idA, Entry: ptr(NewEntry(idA, user, 2, nil, nil))}},
		"invalid version":           {{Op: OpPut, Entry: ptr(NewEntry(idB, user, 0, nil, nil))}},
		"uppercase id":              {{Op: OpPut, Entry: ptr(NewEntry("00000000-0000-4000-8000-00000000000B", user, 1, nil, nil))}},
		"negative quota":            {{Op: OpPut, Entry: ptr(NewEntry(idB, user, 1, nil, ptr(int64(-1))))}},
		"valid_until not canonical": {{Op: OpPut, Entry: &Entry{EntitlementID: idB, UserID: user, Version: 1, ValidUntil: ptr("2027-01-02T00:04:05Z")}}},
	} {
		if _, err := base.Apply(ops); !errors.Is(err, ErrInvalid) {
			t.Errorf("%s: %v", name, err)
		}
	}
}

func TestFromEntriesRefusesRepeats(t *testing.T) {
	if _, err := FromEntries([]Entry{NewEntry(idA, user, 1, nil, nil), NewEntry(idA, user, 2, nil, nil)}); !errors.Is(err, ErrInvalid) {
		t.Fatalf("repeated entry: %v", err)
	}
}

// The order must come from the sort, not from the map: with two entries a
// comparator that never says "less" still gave the right order in some runs
// (Go randomises map iteration; 7 of 300 runs on the test VPS), so the
// mutation "canonical order of entries" survived a full run there
// (2026-12-02). Sixteen entries read twenty times make a pass by chance far
// less likely (300 of 300 runs caught it), but not impossible: the map order
// is still random, so this is not a strictly deterministic check.
func TestEntriesAreSortedWhateverTheMapOrder(t *testing.T) {
	var entries []Entry
	for i := 15; i >= 0; i-- {
		entries = append(entries, NewEntry(fmt.Sprintf("00000000-0000-4000-8000-0000000001%02x", i), user, 1, nil, nil))
	}
	s, err := FromEntries(entries)
	if err != nil {
		t.Fatal(err)
	}
	for round := 0; round < 20; round++ {
		got := s.Entries()
		if len(got) != 16 {
			t.Fatalf("%d entries", len(got))
		}
		for i, e := range got {
			if want := fmt.Sprintf("00000000-0000-4000-8000-0000000001%02x", i); e.EntitlementID != want {
				t.Fatalf("round %d: entry %d is %s, want %s", round, i, e.EntitlementID, want)
			}
		}
	}
}
