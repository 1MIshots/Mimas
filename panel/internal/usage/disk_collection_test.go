package usage

import (
	"encoding/json"
	"errors"
	"path/filepath"
	"testing"

	"github.com/1mishots/mimas/agent/accounting"
	"github.com/jackc/pgx/v5/pgxpool"
)

type diskCollection struct {
	ledger    *Store
	pool      *pgxpool.Pool
	agent     *accounting.Store
	run       accounting.Run
	node, dir string
	ids       []string
}

func collectionFixture(t *testing.T, capacity int, names ...string) *diskCollection {
	t.Helper()
	ledger, pool := fixture(t)
	h := &diskCollection{ledger: ledger, pool: pool, ids: rights(t, pool, names...), dir: filepath.Join(t.TempDir(), "accounting")}
	h.node = node(t, pool, "collection-node")
	var err error
	h.agent, err = accounting.Create(testCtx(t), h.dir, accounting.Identity{NodeID: h.node, Epoch: 1}, capacity)
	if err != nil {
		t.Fatal(err)
	}
	h.run, err = h.agent.StartRun(testCtx(t), h.ids)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { h.agent.Close() })
	return h
}
func (h *diskCollection) read(t *testing.T, c map[string]accounting.Counters) {
	t.Helper()
	ticket, err := h.agent.BeginCollection(testCtx(t), h.run)
	if err != nil {
		t.Fatal(err)
	}
	if err = h.agent.CompleteCollection(testCtx(t), ticket, c); err != nil {
		t.Fatal(err)
	}
}
func (h *diskCollection) pending(t *testing.T, limit int) *accounting.Delivery {
	t.Helper()
	d, err := h.agent.Pending(testCtx(t), limit)
	if err != nil {
		t.Fatal(err)
	}
	return d
}
func (h *diskCollection) send(t *testing.T, d *accounting.Delivery) int64 {
	t.Helper()
	data, err := json.Marshal(d)
	if err != nil {
		t.Fatal(err)
	}
	var wire struct {
		Batches   []Batch     `json:"batches"`
		Collected *Collection `json:"collected"`
	}
	if err = json.Unmarshal(data, &wire); err != nil {
		t.Fatal(err)
	}
	ack, err := h.ledger.IngestCollected(testCtx(t), nil, h.node, wire.Batches, wire.Collected)
	if err != nil {
		t.Fatal(err)
	}
	return ack
}
func (h *diskCollection) ack(t *testing.T, d *accounting.Delivery, n int64) {
	t.Helper()
	if err := h.agent.Acknowledge(testCtx(t), d, n); err != nil {
		t.Fatal(err)
	}
}
func (h *diskCollection) age(t *testing.T) {
	t.Helper()
	if _, err := h.pool.Exec(testCtx(t), `UPDATE mimas.usage_progress SET collected_at=now()-interval '1 hour' WHERE node_id=$1`, h.node); err != nil {
		t.Fatal(err)
	}
}
func (h *diskCollection) reopen(t *testing.T) {
	t.Helper()
	if err := h.agent.Close(); err != nil {
		t.Fatal(err)
	}
	var err error
	h.agent, err = accounting.Open(testCtx(t), h.dir, accounting.Identity{NodeID: h.node, Epoch: 1})
	if err != nil {
		t.Fatal(err)
	}
}

func TestDurableCollectionFreshensOnlyAfterTheLastBatchAndOnlyOnce(t *testing.T) {
	h := collectionFixture(t, 8, "first", "second")
	counters := map[string]accounting.Counters{h.ids[0]: {Up: 1, Down: 2}, h.ids[1]: {Up: 3, Down: 4}}
	h.read(t, counters)
	whole := h.pending(t, 128)
	if whole.Collected == nil || whole.Collected.ID != 1 || whole.Collected.Through != 2 || len(whole.Batches) != 2 {
		t.Fatal(whole)
	}
	first := h.pending(t, 1)
	ack := h.send(t, first)
	if ack != 1 {
		t.Fatal(ack)
	}
	h.ack(t, first, ack)
	if r := report(t, h.ledger, whole.Batches[1].EntitlementID); r.State == StateConfirmed {
		t.Fatal("undelivered right appeared confirmed", r)
	}
	last := h.pending(t, 128)
	ack = h.send(t, last)
	for _, id := range h.ids {
		if r := report(t, h.ledger, id); r.State != StateConfirmed {
			t.Fatal(r)
		}
	}
	// Drop that ACK, restart the SQLite handle and deliver the exact mark again.
	h.age(t)
	h.reopen(t)
	repeat := h.pending(t, 128)
	repeatedAck := h.send(t, repeat)
	if repeatedAck != ack {
		t.Fatal(repeatedAck, ack)
	}
	for _, id := range h.ids {
		if r := report(t, h.ledger, id); r.State != StateStale {
			t.Fatal("duplicate mark renewed freshness", r)
		}
	}
	h.ack(t, repeat, repeatedAck)
	// A new successful reading with no byte changes is a fresh confirmed zero.
	h.read(t, counters)
	zero := h.pending(t, 128)
	if len(zero.Batches) != 0 || zero.Collected == nil || zero.Collected.ID != 2 || zero.Collected.Through != 2 {
		t.Fatal(zero)
	}
	h.ack(t, zero, h.send(t, zero))
	for _, id := range h.ids {
		if r := report(t, h.ledger, id); r.State != StateConfirmed {
			t.Fatal(r)
		}
	}
	// Failed external reading: Begin succeeds, Complete is never called.
	h.age(t)
	if _, err := h.agent.BeginCollection(testCtx(t), h.run); err != nil {
		t.Fatal(err)
	}
	empty := h.pending(t, 128)
	if empty.Collected != nil {
		t.Fatal(empty)
	}
	h.send(t, empty)
	for _, id := range h.ids {
		if r := report(t, h.ledger, id); r.State != StateStale {
			t.Fatal("failed external read renewed freshness", r)
		}
	}
}

func TestOlderDiskCollectionAndInvalidCountersCannotRenewFreshness(t *testing.T) {
	h := collectionFixture(t, 8, "counter")
	counters := map[string]accounting.Counters{h.ids[0]: {Up: 7, Down: 8}}
	h.read(t, counters)
	old := h.pending(t, 128)
	h.read(t, counters)
	newer := h.pending(t, 128)
	ack := h.send(t, newer)
	h.age(t)
	h.send(t, old)
	if r := report(t, h.ledger, h.ids[0]); r.State != StateStale || r.Up != 7 {
		t.Fatal("late older mark refreshed or doubled bytes", r)
	}
	h.ack(t, old, ack)
	if h.pending(t, 128).Collected == nil {
		t.Fatal("late ACK retired newer mark")
	}
	ticket, err := h.agent.BeginCollection(testCtx(t), h.run)
	if err != nil {
		t.Fatal(err)
	}
	if err = h.agent.CompleteCollection(testCtx(t), ticket, map[string]accounting.Counters{}); !errors.Is(err, accounting.ErrCounters) {
		t.Fatal(err)
	}
	invalid := h.pending(t, 128)
	if invalid.Collected != nil {
		t.Fatal(invalid)
	}
	h.send(t, invalid)
	if r := report(t, h.ledger, h.ids[0]); r.State != StateStale {
		t.Fatal("missing counter was accepted as confirmed zero", r)
	}
}

func TestFirstZeroDiskCollectionPersistsAndAcknowledgesWithoutPackets(t *testing.T) {
	h := collectionFixture(t, 1, "zero-counter")
	h.read(t, map[string]accounting.Counters{h.ids[0]: {}})
	h.reopen(t)
	// The zero reading of the previous process is kept, but is not fresh.
	if d := h.pending(t, 128); len(d.Batches) != 0 || d.Collected != nil {
		t.Fatal(d)
	}
	h.read(t, map[string]accounting.Counters{h.ids[0]: {}})
	d := h.pending(t, 128)
	if len(d.Batches) != 0 || d.Collected == nil || *d.Collected != (accounting.Collection{ID: 2, Through: 0}) {
		t.Fatal(d)
	}
	ack := h.send(t, d)
	if ack != 0 {
		t.Fatal(ack)
	}
	if r := report(t, h.ledger, h.ids[0]); r.State != StateConfirmed || r.Up != 0 || r.Down != 0 {
		t.Fatal(r)
	}
	h.age(t)
	h.send(t, d)
	if r := report(t, h.ledger, h.ids[0]); r.State != StateStale {
		t.Fatal(r)
	}
	h.ack(t, d, 0)
	if h.pending(t, 128).Collected != nil {
		t.Fatal("ACK zero did not retire zero-reading mark")
	}
}

func TestNewEngineCollectionDoesNotHideAnUnknownTail(t *testing.T) {
	h := collectionFixture(t, 8, "unknown-tail")
	h.read(t, map[string]accounting.Counters{h.ids[0]: {Up: 7, Down: 8}})
	first := h.pending(t, 128)
	h.ack(t, first, h.send(t, first))
	var err error
	h.run, err = h.agent.StartRun(testCtx(t), h.ids)
	if err != nil {
		t.Fatal(err)
	}
	h.read(t, map[string]accounting.Counters{h.ids[0]: {}})
	next := h.pending(t, 128)
	if next.Collected == nil || next.Collected.ID != 2 || len(next.Batches) != 1 || next.Batches[0].Kind != KindLost {
		t.Fatal(next)
	}
	h.ack(t, next, h.send(t, next))
	var seenID int64
	if err = h.pool.QueryRow(testCtx(t), `SELECT collected_id FROM mimas.usage_progress WHERE node_id=$1`, h.node).Scan(&seenID); err != nil || seenID != 2 {
		t.Fatal(seenID, err)
	}
	if r := report(t, h.ledger, h.ids[0]); r.State != StateUncertain || !r.Uncertain || r.Up != 7 || r.Down != 8 {
		t.Fatal("fresh reading cleared unknown bytes", r)
	}
}

// Downtime and an agent restart (review of #47): the panel stored the first
// reading, then was unreachable for an hour while the agent read again and
// restarted. The batch arrives once with its number, but the reading taken
// before the restart does not renew freshness; a full reading of the new
// process does.
func TestDowntimeAndAgentRestartDoNotRenewFreshnessWithAnOldReading(t *testing.T) {
	h := collectionFixture(t, 8, "downtime")
	h.read(t, map[string]accounting.Counters{h.ids[0]: {Up: 7, Down: 8}})
	first := h.pending(t, 128)
	h.ack(t, first, h.send(t, first))
	h.age(t)                                                               // an hour of downtime
	h.read(t, map[string]accounting.Counters{h.ids[0]: {Up: 9, Down: 10}}) // never delivered
	h.reopen(t)
	d := h.pending(t, 128)
	if len(d.Batches) != 1 || d.Batches[0].Seq != 2 || d.Batches[0].Up != 2 || d.Batches[0].Down != 2 {
		t.Fatal(d.Batches)
	}
	ack := h.send(t, d)
	if ack != 2 {
		t.Fatal(ack)
	}
	h.ack(t, d, ack)
	if r := report(t, h.ledger, h.ids[0]); r.State != StateStale || r.Up != 9 || r.Down != 10 {
		t.Fatal("a reading taken before the restart renewed freshness", r)
	}
	if d.Collected != nil {
		t.Fatal(*d.Collected)
	}
	h.read(t, map[string]accounting.Counters{h.ids[0]: {Up: 9, Down: 10}})
	fresh := h.pending(t, 128)
	if fresh.Collected == nil || *fresh.Collected != (accounting.Collection{ID: 3, Through: 2}) || len(fresh.Batches) != 0 {
		t.Fatal(fresh)
	}
	h.ack(t, fresh, h.send(t, fresh))
	if r := report(t, h.ledger, h.ids[0]); r.State != StateConfirmed || r.Up != 9 || r.Down != 10 {
		t.Fatal(r)
	}
}
