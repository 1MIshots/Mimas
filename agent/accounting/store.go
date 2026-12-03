package accounting

import (
	"context"
	"crypto/rand"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"math"
	"slices"
	"sort"
)

func load(ctx context.Context, q interface {
	QueryRowContext(context.Context, string, ...any) *sql.Row
}) (state, error) {
	var data []byte
	if err := q.QueryRowContext(ctx, `SELECT data FROM accounting WHERE singleton=1`).Scan(&data); err != nil {
		return state{}, err
	}
	var v state
	if err := json.Unmarshal(data, &v); err != nil {
		return state{}, ErrInvalid
	}
	if err := v.validate(); err != nil {
		return state{}, err
	}
	return v, nil
}

// Every update reads the last committed state under BEGIN IMMEDIATE. No
// in-memory counter cache can outlive a rollback or overwrite another handle.
func (s *Store) change(ctx context.Context, f func(*state) error) error {
	return s.write(ctx, func(tx *sql.Tx) error {
		v, err := load(ctx, tx)
		if err != nil {
			return err
		}
		if v.Identity != s.identity {
			return ErrIdentity
		}
		if err = f(&v); err != nil {
			return err
		}
		if err = v.validate(); err != nil {
			return err
		}
		data, err := json.Marshal(v)
		if err != nil {
			return err
		}
		if len(data) > 2097152 {
			return ErrFull
		}
		_, err = tx.ExecContext(ctx, `UPDATE accounting SET data=? WHERE singleton=1`, data)
		return err
	})
}

func (v state) validate() error {
	if v.Run.ID == "" && v.Readings != 0 {
		return ErrInvalid
	}
	if v.Readings < 0 || v.CompletedReading < 0 || v.CompletedReading > v.Readings {
		return ErrInvalid
	}
	if v.ActiveReading && (v.Readings == 0 || v.CompletedReading != 0 || v.Collection != nil) {
		return ErrInvalid
	}
	if v.CompletedReading != 0 && (v.CompletedReading != v.Readings || v.CompletedHash == ([32]byte{})) {
		return ErrInvalid
	}
	if v.CompletedReading == 0 && v.CompletedHash != ([32]byte{}) {
		return ErrInvalid
	}
	if v.Collection != nil && (v.Collection.ID < 1 || v.Collection.ID != v.CompletedReading || v.Collection.Through < 0 || v.Collection.Through > v.NextSeq) {
		return ErrInvalid
	}
	if !validIdentity(v.Identity) || v.Capacity < 1 || v.Capacity > MaxPending || v.AckedSeq < 0 || v.NextSeq < v.AckedSeq || len(v.Pending) > v.Capacity || v.NextSeq-v.AckedSeq != int64(len(v.Pending)) || len(v.Last)+len(v.Finals) > MaxRights || v.Last == nil || v.Finals == nil {
		return ErrInvalid
	}
	if (v.Run.CounterEpoch == 0) != (v.Run.ID == "") || v.Run.CounterEpoch < 0 || len(v.Run.ID) > 64 {
		return ErrInvalid
	}
	if v.Run.ID == "" && (v.NextSeq != 0 || len(v.Last)+len(v.Finals) != 0) {
		return ErrInvalid
	}
	for _, rights := range []map[string]Counters{v.Last, v.Finals} {
		for id, c := range rights {
			if !nodeIDPattern.MatchString(id) || c.Up < 0 || c.Down < 0 {
				return ErrInvalid
			}
		}
	}
	for id := range v.Finals {
		if _, ok := v.Last[id]; ok {
			return ErrInvalid
		}
	}
	for i, b := range v.Pending {
		if b.Seq != v.AckedSeq+int64(i)+1 || b.CounterEpoch < 1 || b.CounterEpoch > v.Run.CounterEpoch || b.EngineRun == "" || len(b.EngineRun) > 64 || !nodeIDPattern.MatchString(b.EntitlementID) || b.Up < 0 || b.Down < 0 || b.CumUp < b.Up || b.CumDown < b.Down || b.Up > math.MaxInt64-b.Down {
			return ErrInvalid
		}
		if b.Kind != "usage" && b.Kind != "final" && b.Kind != "lost" {
			return ErrInvalid
		}
		if b.Kind == "lost" && (b.Up != 0 || b.Down != 0) {
			return ErrInvalid
		}
	}
	return nil
}

func sorted(rights map[string]Counters) []string {
	ids := make([]string, 0, len(rights))
	for id := range rights {
		ids = append(ids, id)
	}
	sort.Strings(ids)
	return ids
}
func (v *state) issue(id, kind string, delta, cum Counters) error {
	if len(v.Pending) >= v.Capacity {
		return ErrFull
	}
	if v.NextSeq == math.MaxInt64 || delta.Up > math.MaxInt64-delta.Down {
		return ErrOverflow
	}
	v.NextSeq++
	v.Pending = append(v.Pending, Batch{Seq: v.NextSeq, CounterEpoch: v.Run.CounterEpoch, EngineRun: v.Run.ID, EntitlementID: id, Kind: kind, Up: delta.Up, Down: delta.Down, CumUp: cum.Up, CumDown: cum.Down})
	return nil
}

// StartRun commits the new random engine identity before returning it to
// the caller for launch. An error never authorizes launching an engine.
// Every still-served right of the old run first gets a conservative lost.
func (s *Store) StartRun(ctx context.Context, rights []string) (Run, error) {
	if len(rights) > MaxRights {
		return Run{}, ErrInvalid
	}
	ids := make(map[string]Counters, len(rights))
	for _, id := range rights {
		if !nodeIDPattern.MatchString(id) {
			return Run{}, ErrInvalid
		}
		if _, ok := ids[id]; ok {
			return Run{}, ErrInvalid
		}
		ids[id] = Counters{}
	}
	var random [16]byte
	if _, err := rand.Read(random[:]); err != nil {
		return Run{}, err
	}
	var out Run
	err := s.change(ctx, func(v *state) error {
		if len(rights) > v.Capacity {
			return ErrFull
		}
		if v.Run.CounterEpoch == math.MaxInt64 {
			return ErrOverflow
		}
		for _, id := range sorted(v.Last) {
			if err := v.issue(id, "lost", Counters{}, v.Last[id]); err != nil {
				return err
			}
		}
		v.clearCollection()
		v.Run = Run{hex.EncodeToString(random[:]), v.Run.CounterEpoch + 1}
		v.Last, v.Finals = ids, map[string]Counters{}
		out = v.Run
		return nil
	})
	if err != nil {
		return Run{}, err
	}
	return out, nil
}

// Record accepts a complete cumulative snapshot, including explicit zero
// counters for served rights. Missing or decreasing is never inferred zero.
// Last-seen and all deltas are committed together; no partial reading.
func (s *Store) Record(ctx context.Context, run Run, counters map[string]Counters) error {
	var readingErr error
	err := s.change(ctx, func(v *state) error {
		if run != v.Run || run.ID == "" {
			return ErrRun
		}
		candidate := v.clone()
		readingErr = recordSnapshot(&candidate, counters)
		v.clearCollection()
		if readingErr != nil {
			return nil
		}
		candidate.clearCollection()
		*v = candidate
		return nil
	})
	if err != nil {
		return err
	}
	return readingErr
}

func recordSnapshot(v *state, counters map[string]Counters) error {
	for id := range v.Last {
		if _, ok := counters[id]; !ok {
			return ErrCounters
		}
	}
	for id, cur := range counters {
		prev, ok := v.Last[id]
		if !ok {
			if final, ok := v.Finals[id]; ok && final == cur {
				continue
			}
			return ErrCounters
		}
		if cur.Up < prev.Up || cur.Down < prev.Down {
			return ErrCounters
		}
	}
	for _, id := range sorted(counters) {
		cur, prev := counters[id], v.Last[id]
		if _, final := v.Finals[id]; final {
			continue
		}
		if cur != prev {
			if err := v.issue(id, "usage", Counters{cur.Up - prev.Up, cur.Down - prev.Down}, cur); err != nil {
				return err
			}
		}
		v.Last[id] = cur
	}
	return nil
}

// Finalize is called only after confirmed engine removal and an explicit
// final reading. The retained final counter may remain unchanged or vanish.
func (s *Store) Finalize(ctx context.Context, run Run, id string, cur Counters) error {
	return s.change(ctx, func(v *state) error {
		if run != v.Run || run.ID == "" {
			return ErrRun
		}
		prev, ok := v.Last[id]
		if !ok || cur.Up < prev.Up || cur.Down < prev.Down {
			return ErrCounters
		}
		if err := v.issue(id, "final", Counters{cur.Up - prev.Up, cur.Down - prev.Down}, cur); err != nil {
			return err
		}
		v.clearCollection()
		delete(v.Last, id)
		v.Finals[id] = cur
		return nil
	})
}

func (s *Store) Pending(ctx context.Context, limit int) (*Delivery, error) {
	if limit < 1 || limit > MaxDelivery {
		return nil, ErrInvalid
	}
	v, err := load(ctx, s.db)
	if err != nil {
		return nil, err
	}
	if v.Identity != s.identity {
		return nil, ErrIdentity
	}
	batches := slices.Clone(v.Pending[:min(limit, len(v.Pending))])
	through := v.AckedSeq
	var total int64
	for i, b := range batches {
		if b.Up+b.Down > math.MaxInt64-total {
			batches = batches[:i]
			break
		}
		total += b.Up + b.Down
		through = b.Seq
	}
	d := &Delivery{Batches: batches, store: s, through: through}
	// A mark is delivered only by the process that completed its reading
	// (ADR-0021 У1, review of #47). It carries no time and the panel dates
	// it on arrival: after downtime and a restart an older reading would
	// look fresh. The batches, numbers and ACK position stay as they were.
	if v.Collection != nil && v.Collection.ID > s.readBefore {
		c := *v.Collection
		d.Collected = &c
		d.collectionID = c.ID
	}
	return d, nil
}

// Acknowledge requires the authenticated panel's reply for this exact
// delivery, never more than was sent. A lost ACK leaves the outbox intact.
func (s *Store) Acknowledge(ctx context.Context, d *Delivery, acked int64) error {
	if d == nil || d.store != s || acked < 0 || acked > d.through {
		return ErrInvalid
	}
	return s.change(ctx, func(v *state) error {
		if acked > v.AckedSeq {
			v.Pending = slices.DeleteFunc(v.Pending, func(b Batch) bool { return b.Seq <= acked })
			v.AckedSeq = acked
		}
		if v.Collection != nil && d.collectionID == v.Collection.ID && acked >= v.Collection.Through {
			v.Collection = nil
		}
		return nil
	})
}

func (s *Store) Status(ctx context.Context) (Status, error) {
	v, err := load(ctx, s.db)
	if err != nil {
		return Status{}, err
	}
	return Status{Identity: v.Identity, Run: v.Run, NextSeq: v.NextSeq, AckedSeq: v.AckedSeq, Pending: len(v.Pending), Capacity: v.Capacity}, nil
}
