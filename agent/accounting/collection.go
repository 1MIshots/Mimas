package accounting

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"maps"
	"math"
	"slices"
)

func (v state) clone() state {
	v.Last = maps.Clone(v.Last)
	v.Finals = maps.Clone(v.Finals)
	v.Pending = slices.Clone(v.Pending)
	return v
}

func (v *state) clearCollection() {
	v.Collection = nil
	v.ActiveReading = false
	v.CompletedReading = 0
	v.CompletedHash = [32]byte{}
}

// BeginCollection must succeed before the caller reads external counters.
// Its durable generation fences older tickets, including across handles.
func (s *Store) BeginCollection(ctx context.Context, run Run) (*Reading, error) {
	var ticket *Reading
	err := s.change(ctx, func(v *state) error {
		if run != v.Run || run.ID == "" {
			return ErrRun
		}
		if v.Readings == math.MaxInt64 {
			return ErrOverflow
		}
		v.clearCollection()
		v.Readings++
		v.ActiveReading = true
		ticket = &Reading{store: s, run: run, id: v.Readings}
		return nil
	})
	if err != nil {
		return nil, err
	}
	return ticket, nil
}

// CompleteCollection publishes a mark only with a full committed snapshot.
// Repeating this same ticket and snapshot is idempotent after ambiguous
// commit, even if its mark was already acknowledged. Conflicting retries
// never change a newer reading or resurrect an acknowledged mark.
func (s *Store) CompleteCollection(ctx context.Context, reading *Reading, counters map[string]Counters) error {
	if reading == nil || reading.store != s {
		return ErrReading
	}
	if counters == nil {
		counters = map[string]Counters{}
	}
	encoded, err := json.Marshal(counters)
	if err != nil {
		return err
	}
	digest := sha256.Sum256(encoded)
	var readingErr error
	err = s.change(ctx, func(v *state) error {
		if v.Run != reading.run || v.Readings != reading.id {
			return ErrReading
		}
		if !v.ActiveReading {
			if v.CompletedReading == reading.id && v.CompletedHash == digest {
				return nil
			}
			return ErrReading
		}
		candidate := v.clone()
		readingErr = recordSnapshot(&candidate, counters)
		v.clearCollection()
		if readingErr != nil {
			return nil
		}
		candidate.ActiveReading = false
		candidate.CompletedReading = reading.id
		candidate.CompletedHash = digest
		candidate.Collection = &Collection{ID: reading.id, Through: candidate.NextSeq}
		*v = candidate
		return nil
	})
	if err != nil {
		return err
	}
	return readingErr
}
