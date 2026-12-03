package journal

import (
	"context"
	"database/sql"
	"errors"
	"math"
	"regexp"
	"time"
	"unicode/utf8"
)

var idPattern = regexp.MustCompile(`^[a-zA-Z0-9._:-]{1,128}$`)
var kindPattern = regexp.MustCompile(`^[a-z][a-z0-9._-]{0,63}$`)

func (s *Store) checkEpoch(epoch int64) error {
	if epoch != s.identity.Epoch {
		return ErrIdentity
	}
	return nil
}

func validRef(r Ref) bool { return idPattern.MatchString(r.ID) && r.Seq > 0 && r.Epoch > 0 }
func validResult(r Result) bool {
	return (r.State == Applied || r.State == Failed) && utf8.ValidString(r.Reason) && len(r.Reason) <= 512
}

type queryer interface {
	QueryRowContext(context.Context, string, ...any) *sql.Row
}

func load(ctx context.Context, q queryer, epoch, seq int64) (Entry, error) {
	var e Entry
	var hash []byte
	var deadline int64
	err := q.QueryRowContext(ctx, `SELECT seq,id,kind,payload_hash,deadline,state,reason,confirmed FROM commands WHERE seq=?`, seq).
		Scan(&e.Seq, &e.ID, &e.Kind, &hash, &deadline, &e.State, &e.Reason, &e.Confirmed)
	if errors.Is(err, sql.ErrNoRows) {
		return Entry{}, ErrNotFound
	}
	if err != nil {
		return Entry{}, err
	}
	if len(hash) != 32 {
		return Entry{}, ErrInvalid
	}
	copy(e.PayloadHash[:], hash)
	e.Epoch, e.Deadline = epoch, time.Unix(0, deadline).UTC()
	return e, nil
}

func sameCommand(a, b Command) bool {
	return a.Ref == b.Ref && a.Kind == b.Kind && a.PayloadHash == b.PayloadHash && a.Deadline.Equal(b.Deadline)
}

// Prepare durably reserves the single attempt before returning a Permit.
// An existing uncertain intent never receives another Permit, including
// after process death or an ambiguous commit response. The caller must
// separately check boot-clock deadlines/leases immediately before execution.
func (s *Store) Prepare(ctx context.Context, c Command) (Receipt, error) {
	if err := s.checkEpoch(c.Epoch); err != nil {
		return Receipt{}, err
	}
	nanos := c.Deadline.UnixNano()
	if !validRef(c.Ref) || !kindPattern.MatchString(c.Kind) || nanos <= 0 || !time.Unix(0, nanos).Equal(c.Deadline) {
		return Receipt{}, ErrInvalid
	}
	var receipt Receipt
	var execute bool
	err := s.write(ctx, func(tx *sql.Tx) error {
		old, err := load(ctx, tx, c.Epoch, c.Seq)
		if err == nil {
			if !sameCommand(old.Command, c) {
				return ErrConflict
			}
			receipt.Entry = old
			return nil
		}
		if !errors.Is(err, ErrNotFound) {
			return err
		}
		var high int64
		if err := tx.QueryRowContext(ctx, `SELECT high_water FROM metadata WHERE singleton=1`).Scan(&high); err != nil {
			return err
		}
		if c.Seq <= high {
			return ErrReplay
		}
		var reused, count int
		if err := tx.QueryRowContext(ctx, `SELECT count(*) FROM commands WHERE id=?`, c.ID).Scan(&reused); err != nil {
			return err
		}
		if reused != 0 {
			return ErrConflict
		}
		if err := tx.QueryRowContext(ctx, `SELECT count(*) FROM commands`).Scan(&count); err != nil {
			return err
		}
		if count >= MaxEntries {
			return ErrFull
		}
		receipt.Entry = Entry{Command: c, Result: Result{State: NeedsCheck}}
		// This is an intent, not an execution result. The executor checks
		// boot-clock deadlines and leases after this intent commits.
		execute = true
		if _, err := tx.ExecContext(ctx, `INSERT INTO commands(seq,id,kind,payload_hash,deadline,state,reason) VALUES(?,?,?,?,?,?,?)`,
			c.Seq, c.ID, c.Kind, c.PayloadHash[:], nanos, receipt.State, receipt.Reason); err != nil {
			return err
		}
		return nil
	})
	if err != nil {
		return Receipt{}, err
	} // a failed/ambiguous commit never grants execution
	if execute {
		receipt.Permit = &Permit{store: s, ref: c.Ref}
	}
	return receipt, nil
}

// Complete records a proven result for the in-process attempt. An error
// whose side effects are unknown must NOT be turned into Failed by a caller.
func (s *Store) Complete(ctx context.Context, permit *Permit, result Result) (Entry, error) {
	if permit == nil || permit.store != s || !validResult(result) {
		return Entry{}, ErrInvalid
	}
	var out Entry
	err := s.write(ctx, func(tx *sql.Tx) error {
		e, err := load(ctx, tx, s.identity.Epoch, permit.ref.Seq)
		if err != nil {
			return err
		}
		if e.Ref != permit.ref {
			return ErrConflict
		}
		if e.State != NeedsCheck {
			if e.Result != result {
				return ErrConflict
			}
			out = e
			return nil
		}
		if e.Confirmed {
			return ErrConflict
		} // panel already settled the command
		if _, err := tx.ExecContext(ctx, `UPDATE commands SET state=?,reason=? WHERE seq=?`, result.State, result.Reason, e.Seq); err != nil {
			return err
		}
		out = e
		out.Result = result
		return bumpWater(ctx, tx)
	})
	if err != nil {
		return Entry{}, err
	}
	return out, nil
}

func bumpWater(ctx context.Context, tx *sql.Tx) error {
	var high int64
	if err := tx.QueryRowContext(ctx, `SELECT high_water FROM metadata WHERE singleton=1`).Scan(&high); err != nil {
		return err
	}
	for high < math.MaxInt64 {
		var state State
		err := tx.QueryRowContext(ctx, `SELECT state FROM commands WHERE seq=?`, high+1).Scan(&state)
		if errors.Is(err, sql.ErrNoRows) {
			break
		}
		if err != nil {
			return err
		}
		if state != Applied && state != Failed {
			break
		}
		high++
	}
	_, err := tx.ExecContext(ctx, `UPDATE metadata SET high_water=? WHERE singleton=1`, high)
	return err
}

func (s *Store) Confirm(ctx context.Context, ref Ref, result Result) error {
	if err := s.checkEpoch(ref.Epoch); err != nil {
		return err
	}
	if !validRef(ref) || !validResult(result) {
		return ErrInvalid
	}
	return s.write(ctx, func(tx *sql.Tx) error {
		e, err := load(ctx, tx, ref.Epoch, ref.Seq)
		if err != nil {
			return err
		}
		if e.Ref != ref || e.Result != result {
			return ErrConflict
		}
		_, err = tx.ExecContext(ctx, `UPDATE commands SET confirmed=1 WHERE seq=?`, ref.Seq)
		return err
	})
}

func validRefs(epoch int64, refs []Ref) bool {
	if len(refs) > MaxEntries {
		return false
	}
	ids, seqs := map[string]bool{}, map[int64]bool{}
	for _, r := range refs {
		if !validRef(r) || r.Epoch != epoch || ids[r.ID] || seqs[r.Seq] {
			return false
		}
		ids[r.ID], seqs[r.Seq] = true, true
	}
	return true
}

// AdvanceFloor accepts only the panel's authenticated, complete floor/list
// pair at this epoch. A listed needs_check retains its local result, even if
// an earlier ACK had confirmed it. Missing local results are never invented.
func (s *Store) AdvanceFloor(ctx context.Context, epoch, floor int64, waiting []Ref) error {
	if err := s.checkEpoch(epoch); err != nil {
		return err
	}
	if floor < 1 || !validRefs(epoch, waiting) {
		return ErrInvalid
	}
	return s.write(ctx, func(tx *sql.Tx) error {
		var previous int64
		if err := tx.QueryRowContext(ctx, `SELECT floor FROM metadata WHERE singleton=1`).Scan(&previous); err != nil {
			return err
		}
		if floor < previous {
			return nil
		}
		if _, err := tx.ExecContext(ctx, `UPDATE metadata SET floor=?,high_water=max(high_water,?-1) WHERE singleton=1`, floor, floor); err != nil {
			return err
		}
		if _, err := tx.ExecContext(ctx, `UPDATE commands SET confirmed=1 WHERE seq<?`, floor); err != nil {
			return err
		}
		for _, ref := range waiting {
			e, err := load(ctx, tx, epoch, ref.Seq)
			if errors.Is(err, ErrNotFound) {
				continue
			}
			if err != nil {
				return err
			}
			if e.Ref != ref {
				return ErrConflict
			}
			if _, err := tx.ExecContext(ctx, `UPDATE commands SET confirmed=0 WHERE seq=?`, ref.Seq); err != nil {
				return err
			}
		}
		return bumpWater(ctx, tx)
	})
}

func (s *Store) Prune(ctx context.Context) (int64, error) {
	var n int64
	err := s.write(ctx, func(tx *sql.Tx) error {
		r, err := tx.ExecContext(ctx, `DELETE FROM commands WHERE confirmed=1 AND seq<=(SELECT high_water FROM metadata WHERE singleton=1)`)
		if err != nil {
			return err
		}
		n, err = r.RowsAffected()
		return err
	})
	if err != nil {
		return 0, err
	}
	return n, nil
}

func (s *Store) Reconcile(ctx context.Context, epoch int64, refs []Ref) ([]Entry, error) {
	if err := s.checkEpoch(epoch); err != nil {
		return nil, err
	}
	if !validRefs(epoch, refs) {
		return nil, ErrInvalid
	}
	out := make([]Entry, 0, len(refs))
	for _, ref := range refs {
		e, err := load(ctx, s.db, epoch, ref.Seq)
		if errors.Is(err, ErrNotFound) {
			continue
		}
		if err != nil {
			return nil, err
		}
		if e.Ref != ref {
			return nil, ErrConflict
		}
		if e.State == Applied || e.State == Failed {
			out = append(out, e)
		}
	}
	return out, nil
}

func (s *Store) Stats(ctx context.Context) (Stats, error) {
	var out Stats
	err := s.db.QueryRowContext(ctx, `SELECT node_id,epoch,high_water,floor,(SELECT count(*) FROM commands) FROM metadata WHERE singleton=1`).
		Scan(&out.NodeID, &out.Epoch, &out.HighWater, &out.Floor, &out.Entries)
	return out, err
}
