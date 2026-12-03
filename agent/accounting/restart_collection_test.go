package accounting

import (
	"errors"
	"testing"
)

// After downtime and a restart of the agent process the batches, their
// numbers and the ACK position survive, but a mark of a reading taken
// before the restart is never delivered again (ADR-0021 У1, review of #47):
// the mark carries no time and the panel dates it on arrival, so after any
// downtime an old reading would look fresh. Only a full reading of the new
// process marks again. Both a clean close and a crash copy with its WAL.
func TestCollectionMarkIsDeliveredOnlyByTheProcessThatRead(t *testing.T) {
	for name, crash := range map[string]bool{"clean restart": false, "crash with WAL": true} {
		t.Run(name, func(t *testing.T) {
			s, dir, r := fixture(t, 8)
			complete(t, s, begin(t, s, r), map[string]Counters{right: {10, 20}}) // reading 1, seq 1
			check(t, s.Acknowledge(ctx, pending(t, s), 1))                       // the panel stored it
			complete(t, s, begin(t, s, r), map[string]Counters{right: {15, 20}}) // reading 2, seq 2
			// The panel is unreachable: the delivery is never acknowledged.
			stale := pending(t, s)
			if stale.Collected == nil || *stale.Collected != (Collection{ID: 2, Through: 2}) || len(stale.Batches) != 1 {
				t.Fatalf("before the restart: %+v", stale)
			}
			from := dir
			if crash {
				from = crashCopy(t, dir)
			} else {
				check(t, s.Close())
			}
			s2, err := Open(ctx, from, identity)
			check(t, err)
			defer s2.Close()
			d := pending(t, s2)
			if d.Collected != nil {
				t.Fatalf("a reading of the previous process was delivered as fresh: %+v", *d.Collected)
			}
			if len(d.Batches) != 1 || d.Batches[0].Seq != 2 || d.Batches[0].Up != 5 || d.Batches[0].Down != 0 {
				t.Fatalf("batches after the restart: %+v", d.Batches)
			}
			if st := status(t, s2); st.AckedSeq != 1 || st.NextSeq != 2 || st.Pending != 1 {
				t.Fatalf("numbers after the restart: %+v", st)
			}
			if err := s2.Acknowledge(ctx, stale, 2); !errors.Is(err, ErrInvalid) {
				t.Fatalf("a delivery of the previous process was acknowledged: %v", err)
			}
			check(t, s2.Acknowledge(ctx, d, 2))
			if c := pending(t, s2).Collected; c != nil {
				t.Fatalf("the old mark came back after the ACK: %+v", *c)
			}
			complete(t, s2, begin(t, s2, r), map[string]Counters{right: {16, 21}}) // reading 3, seq 3
			d = pending(t, s2)
			if d.Collected == nil || *d.Collected != (Collection{ID: 3, Through: 3}) || len(d.Batches) != 1 || d.Batches[0].Seq != 3 {
				t.Fatalf("a full reading of the new process: %+v %+v", d.Collected, d.Batches)
			}
		})
	}
}
