package journal

import (
	"bytes"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"testing"
)

var (
	errCrash      = errors.New("simulated crash during save")
	errAfterWrite = errors.New("new bytes replaced the file, then directory fsync failed")
)

// memStore keeps the last durable bytes. A failed Save leaves them unchanged,
// as an atomic rename would.
type memStore struct {
	data           []byte
	failSave       func() bool
	failAfterWrite func() bool // the write lands, yet Save reports an error
}

func (m *memStore) Create(b []byte) error {
	if m.data != nil {
		return ErrExists
	}
	m.data = append([]byte(nil), b...)
	return nil
}

func (m *memStore) Load() ([]byte, error) {
	if m.data == nil {
		return nil, ErrNoState
	}
	return append([]byte(nil), m.data...), nil
}

func (m *memStore) Save(b []byte) error {
	if m.failSave != nil && m.failSave() {
		return errCrash
	}
	m.data = append([]byte(nil), b...)
	if m.failAfterWrite != nil && m.failAfterWrite() {
		return errAfterWrite
	}
	return nil
}

func reading(instance string, users map[string]Counters) Reading {
	return Reading{Instance: instance, Users: users}
}

func started(t *testing.T, users ...string) (*memStore, *Journal) {
	t.Helper()
	store := &memStore{}
	if err := Init(store, "node-a"); err != nil {
		t.Fatal(err)
	}
	j := mustOpen(t, store)
	if _, err := j.StartInstance("i1", users); err != nil {
		t.Fatal(err)
	}
	return store, j
}

func mustOpen(t *testing.T, store Store) *Journal {
	t.Helper()
	j, err := Open(store)
	if err != nil {
		t.Fatal(err)
	}
	return j
}

func TestCollectPersistsBatchesBeforeReturningThem(t *testing.T) {
	store, j := started(t, "alice")
	got, err := j.Collect(reading("i1", map[string]Counters{"alice": {Up: 10, Down: 300}}))
	if err != nil || len(got) != 1 {
		t.Fatalf("collect = %v, %v", got, err)
	}
	want := Batch{Node: "node-a", Instance: "i1", Epoch: 1, Seq: 1, User: "alice", Kind: KindUsage,
		Up: 10, Down: 300, CumUp: 10, CumDown: 300}
	if got[0] != want {
		t.Fatalf("batch = %+v, want %+v", got[0], want)
	}
	reopened := mustOpen(t, store) // the caller crashed right after Collect returned
	if !reflect.DeepEqual(reopened.Pending(), []Batch{want}) {
		t.Fatalf("durable pending = %+v", reopened.Pending())
	}
}

func TestFailedSaveDoesNotAdvanceLastSeenOrSequence(t *testing.T) {
	store, j := started(t, "alice")
	store.failSave = func() bool { return true }
	if _, err := j.Collect(reading("i1", map[string]Counters{"alice": {Up: 5, Down: 50}})); !errors.Is(err, errCrash) {
		t.Fatalf("collect with failing store = %v", err)
	}
	store.failSave = nil
	got, err := j.Collect(reading("i1", map[string]Counters{"alice": {Up: 7, Down: 70}}))
	if err != nil || len(got) != 1 || got[0].Seq != 1 || got[0].Up != 7 || got[0].Down != 70 {
		t.Fatalf("bytes or sequence lost after a failed save: %+v, %v", got, err)
	}
}

// An error after the rename means durability is unknown: the disk may hold
// either version. The journal treats the write as not committed, never sends
// the unconfirmed version, and any later commit supersedes it. Both the
// continuing process and a crash must end with every byte counted once.
func TestErrorAfterRenameNeitherDuplicatesNorLosesASequence(t *testing.T) {
	for _, crash := range []bool{false, true} {
		store, j := started(t, "alice")
		if _, err := j.Collect(reading("i1", map[string]Counters{"alice": {Up: 10}})); err != nil {
			t.Fatal(err)
		}
		store.failAfterWrite = func() bool { return true }
		if got, err := j.Collect(reading("i1", map[string]Counters{"alice": {Up: 15}})); !errors.Is(err, errAfterWrite) || got != nil {
			t.Fatalf("error after rename = %+v, %v", got, err)
		}
		store.failAfterWrite = nil
		if len(j.Pending()) != 1 || j.LastSeen()["alice"].Up != 10 {
			t.Fatalf("unconfirmed version became visible: %+v", j.Pending())
		}
		panel := NewPanel()
		if _, err := panel.Ingest(j.Pending()); err != nil { // only the confirmed batch may leave
			t.Fatal(err)
		}
		if crash {
			j = mustOpen(t, store) // restart finds the newer bytes on disk
			if pending := j.Pending(); len(pending) != 2 || pending[1].Seq != 2 || pending[1].CumUp != 15 {
				t.Fatalf("crash after rename error: %+v", pending)
			}
		}
		if _, err := j.Collect(reading("i1", map[string]Counters{"alice": {Up: 20}})); err != nil {
			t.Fatal(err)
		}
		if ack, err := panel.Ingest(j.Pending()); err != nil || panel.Totals["alice"].Up != 20 {
			t.Fatalf("crash=%v: ack %d, err %v, totals %+v", crash, ack, err, panel.Totals)
		}
	}
}

func TestFileStoreReportsDirectoryFsyncFailureAfterRename(t *testing.T) {
	path := filepath.Join(t.TempDir(), "journal.json")
	store := FileStore{Path: path}
	if err := store.Create([]byte("old")); err != nil {
		t.Fatal(err)
	}
	defer func(original func(string) error) { syncDir = original }(syncDir)
	failure := errors.New("directory fsync failed")
	syncDir = func(string) error { return failure }
	if err := store.Save([]byte("new")); !errors.Is(err, failure) {
		t.Fatalf("directory fsync failure hidden: %v", err)
	}
	data, err := os.ReadFile(path)
	if err != nil || string(data) != "new" {
		t.Fatalf("rename did not happen before the failure: %q, %v", data, err)
	}
	leftovers, _ := filepath.Glob(filepath.Join(filepath.Dir(path), ".journal-*.tmp"))
	if len(leftovers) != 0 {
		t.Fatalf("temporary files left: %v", leftovers)
	}
}

func TestAckRemovesOnlyConfirmedBatchesDurably(t *testing.T) {
	store, j := started(t, "alice")
	for i := uint64(1); i <= 3; i++ {
		if _, err := j.Collect(reading("i1", map[string]Counters{"alice": {Up: i, Down: i}})); err != nil {
			t.Fatal(err)
		}
	}
	if err := j.Ack(4); !errors.Is(err, ErrAckBeyond) {
		t.Fatalf("ack beyond issued sequence = %v", err)
	}
	if err := j.Ack(2); err != nil {
		t.Fatal(err)
	}
	if err := j.Ack(1); err != nil { // stale ACK is harmless
		t.Fatal(err)
	}
	pending := mustOpen(t, store).Pending()
	if len(pending) != 1 || pending[0].Seq != 3 {
		t.Fatalf("pending after ack = %+v", pending)
	}
}

func TestCounterRegressionOrMissingCounterInOneInstanceIsRefused(t *testing.T) {
	store, j := started(t, "alice")
	if _, err := j.Collect(reading("i1", map[string]Counters{"alice": {Up: 10, Down: 10}})); err != nil {
		t.Fatal(err)
	}
	before, _ := store.Load()
	for name, users := range map[string]map[string]Counters{
		"regressed up":   {"alice": {Up: 9, Down: 10}},
		"regressed down": {"alice": {Up: 10, Down: 9}},
		"missing":        {},
	} {
		if _, err := j.Collect(reading("i1", users)); !errors.Is(err, ErrRegressed) && !errors.Is(err, ErrMissingCounter) {
			t.Fatalf("%s accepted: %v", name, err)
		}
	}
	after, _ := store.Load()
	if string(before) != string(after) {
		t.Fatal("refused reading changed durable state")
	}
}

func TestReadingFromUnknownInstanceIsRefused(t *testing.T) {
	_, j := started(t, "alice")
	for _, instance := range []string{"", "i2"} {
		if _, err := j.Collect(reading(instance, map[string]Counters{"alice": {Up: 1}})); !errors.Is(err, ErrUnknownInstance) {
			t.Fatalf("instance %q accepted: %v", instance, err)
		}
	}
}

func TestNewInstanceStartsEpochAndMarksEveryAuthorizedUserLost(t *testing.T) {
	_, j := started(t, "alice", "bob")
	if _, err := j.Collect(reading("i1", map[string]Counters{"alice": {Up: 4, Down: 40}})); err != nil {
		t.Fatal(err)
	}
	lost, err := j.StartInstance("i2", []string{"alice", "bob"})
	if err != nil {
		t.Fatal(err)
	}
	want := []Batch{
		{Node: "node-a", Instance: "i1", Epoch: 1, Seq: 2, User: "alice", Kind: KindLost, CumUp: 4, CumDown: 40},
		{Node: "node-a", Instance: "i1", Epoch: 1, Seq: 3, User: "bob", Kind: KindLost},
	}
	if !reflect.DeepEqual(lost, want) {
		t.Fatalf("lost batches = %+v", lost)
	}
	got, err := j.Collect(reading("i2", map[string]Counters{"alice": {Up: 1, Down: 2}}))
	if err != nil || len(got) != 1 || got[0].Epoch != 2 || got[0].Up != 1 || got[0].CumUp != 1 {
		t.Fatalf("new instance counters must start a new epoch from zero: %+v, %v", got, err)
	}
	if _, err := j.StartInstance("i2", nil); !errors.Is(err, ErrUnknownInstance) {
		t.Fatalf("restarting into the same instance id = %v", err)
	}
}

func TestReaddOfSameEmailKeepsEpochAndCountsOnlyNewBytes(t *testing.T) {
	_, j := started(t, "alice")
	if _, err := j.Collect(reading("i1", map[string]Counters{"alice": {Up: 10, Down: 100}})); err != nil {
		t.Fatal(err)
	}
	if err := j.BeginRevoke("alice"); err != nil {
		t.Fatal(err)
	}
	final, err := j.Finalize("alice", reading("i1", map[string]Counters{"alice": {Up: 12, Down: 130}}))
	want := Batch{Node: "node-a", Instance: "i1", Epoch: 1, Seq: 2, User: "alice", Kind: KindFinal,
		Up: 2, Down: 30, CumUp: 12, CumDown: 130}
	if err != nil || final != want {
		t.Fatalf("final = %+v, %v", final, err)
	}
	if err := j.Authorize("alice"); err != nil {
		t.Fatal(err)
	}
	got, err := j.Collect(reading("i1", map[string]Counters{"alice": {Up: 15, Down: 150}}))
	if err != nil || len(got) != 1 || got[0].Epoch != 1 || got[0].Up != 3 || got[0].Down != 20 {
		t.Fatalf("re-add must continue the same epoch: %+v, %v", got, err)
	}
}

func TestFinalIsAlwaysRecordedEvenWithoutNewBytes(t *testing.T) {
	_, j := started(t, "alice")
	if err := j.BeginRevoke("alice"); err != nil {
		t.Fatal(err)
	}
	final, err := j.Finalize("alice", reading("i1", map[string]Counters{}))
	if err != nil || final.Kind != KindFinal || final.Up != 0 || final.Seq != 1 {
		t.Fatalf("final without counter = %+v, %v", final, err)
	}
	// Found by the simulation: a final without an engine counter must not
	// invent a known zero counter that later readings are required to contain.
	if _, err := j.Collect(reading("i1", map[string]Counters{})); err != nil {
		t.Fatalf("collect after counterless final = %v", err)
	}
}

func TestRevokeMustFinishBeforeReaddOrRestart(t *testing.T) {
	_, j := started(t, "alice", "bob")
	if _, err := j.Finalize("alice", reading("i1", nil)); !errors.Is(err, ErrNotRevoking) {
		t.Fatalf("final without revoke = %v", err)
	}
	if err := j.BeginRevoke("carol"); !errors.Is(err, ErrNotAuthorized) {
		t.Fatalf("revoke of unknown user = %v", err)
	}
	if err := j.BeginRevoke("alice"); err != nil {
		t.Fatal(err)
	}
	if j.CanReadd("alice") || !j.CanReadd("bob") {
		t.Fatal("re-add must wait for the final reading")
	}
	if err := j.Authorize("alice"); !errors.Is(err, ErrRevokePending) {
		t.Fatalf("authorize during revoke = %v", err)
	}
	if _, err := j.StartInstance("i2", []string{"alice", "bob"}); !errors.Is(err, ErrRevokePending) {
		t.Fatalf("restart may not bring back a revoking user: %v", err)
	}
	lost, err := j.StartInstance("i2", []string{"bob"})
	if err != nil || len(lost) != 2 || lost[0].User != "alice" || lost[0].Kind != KindLost {
		t.Fatalf("unfinished revoke must become an unknown final: %+v, %v", lost, err)
	}
	if !j.CanReadd("alice") {
		t.Fatal("restart without alice completes the revoke")
	}
}

func TestBacklogRefusesWithoutLosingBytes(t *testing.T) {
	_, j := started(t, "alice")
	j.MaxPending = 2
	for i := uint64(1); i <= 2; i++ {
		if _, err := j.Collect(reading("i1", map[string]Counters{"alice": {Up: i}})); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := j.Collect(reading("i1", map[string]Counters{"alice": {Up: 9}})); !errors.Is(err, ErrBacklog) {
		t.Fatalf("full queue = %v", err)
	}
	if err := j.Ack(2); err != nil {
		t.Fatal(err)
	}
	got, err := j.Collect(reading("i1", map[string]Counters{"alice": {Up: 9}}))
	if err != nil || len(got) != 1 || got[0].Up != 7 {
		t.Fatalf("bytes during backlog lost: %+v, %v", got, err)
	}
}

// Found by the simulation: a reading with more users than the queue bound
// must still progress from an empty queue, or collection livelocks.
func TestEmptyQueueAlwaysAcceptsOneReading(t *testing.T) {
	_, j := started(t, "alice", "bob", "carol")
	j.MaxPending = 1
	got, err := j.Collect(reading("i1", map[string]Counters{"alice": {Up: 1}, "bob": {Up: 2}, "carol": {Up: 3}}))
	if err != nil || len(got) != 3 {
		t.Fatalf("one reading from an empty queue = %+v, %v", got, err)
	}
	if err := j.BeginRevoke("alice"); err != nil {
		t.Fatal(err)
	}
	if _, err := j.Finalize("alice", reading("i1", nil)); !errors.Is(err, ErrBacklog) {
		t.Fatalf("final with a full queue = %v", err)
	}
	if err := j.Ack(3); err != nil {
		t.Fatal(err)
	}
	if _, err := j.Finalize("alice", reading("i1", map[string]Counters{"alice": {Up: 1}})); err != nil {
		t.Fatalf("final after the queue drained = %v", err)
	}
}

func TestPanelIngestIsIdempotentInOrderAndChained(t *testing.T) {
	b1 := Batch{Node: "n", Instance: "i", Epoch: 1, Seq: 1, User: "a", Kind: KindUsage, Up: 5, CumUp: 5}
	b2 := Batch{Node: "n", Instance: "i", Epoch: 1, Seq: 2, User: "a", Kind: KindUsage, Up: 3, CumUp: 8}
	p := NewPanel()
	if ack, err := p.Ingest([]Batch{b2}); err != nil || ack != 0 {
		t.Fatalf("gap must wait for resend: %d, %v", ack, err)
	}
	if ack, err := p.Ingest([]Batch{b2, b1, b1}); err != nil || ack != 2 {
		t.Fatalf("ingest = %d, %v", ack, err)
	}
	if ack, err := p.Ingest([]Batch{b1, b2}); err != nil || ack != 2 || p.Totals["a"].Up != 8 {
		t.Fatalf("duplicate counted: %d, %v, %+v", ack, err, p.Totals)
	}
	conflict := b2
	conflict.Up = 4
	if _, err := p.Ingest([]Batch{conflict}); !errors.Is(err, ErrConflict) {
		t.Fatalf("same sequence with other content = %v", err)
	}
	broken := Batch{Node: "n", Instance: "i", Epoch: 1, Seq: 3, User: "a", Kind: KindUsage, Up: 1, CumUp: 99}
	if _, err := p.Ingest([]Batch{broken}); !errors.Is(err, ErrChain) {
		t.Fatalf("cumulative chain mismatch = %v", err)
	}
	lost := Batch{Node: "n", Instance: "i", Epoch: 1, Seq: 3, User: "a", Kind: KindLost, CumUp: 8}
	if ack, err := p.Ingest([]Batch{lost}); err != nil || ack != 3 || !p.Uncertain["a"] {
		t.Fatalf("lost marker = %d, %v, %v", ack, err, p.Uncertain)
	}
}

func TestFileStoreRefusesMissingDuplicateAndCorruptState(t *testing.T) {
	path := filepath.Join(t.TempDir(), "journal.json")
	store := FileStore{Path: path}
	if _, err := Open(store); !errors.Is(err, ErrNoState) {
		t.Fatalf("missing state = %v", err)
	}
	if err := Init(store, "node-a"); err != nil {
		t.Fatal(err)
	}
	if err := Init(store, "node-a"); !errors.Is(err, ErrExists) {
		t.Fatalf("second init = %v", err)
	}
	j := mustOpen(t, store)
	if _, err := j.StartInstance("i1", []string{"alice"}); err != nil {
		t.Fatal(err)
	}
	good, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	for name, data := range map[string][]byte{
		"truncated": good[:len(good)/2],
		"flipped":   flip(good, len(good)-20),
		"empty":     {},
	} {
		if err := os.WriteFile(path, data, 0o600); err != nil {
			t.Fatal(err)
		}
		if _, err := Open(store); !errors.Is(err, ErrCorrupt) {
			t.Fatalf("%s state accepted: %v", name, err)
		}
	}
}

func TestChecksumDetectsValidLookingCounterEdit(t *testing.T) {
	_, j := started(t, "alice")
	if _, err := j.Collect(reading("i1", map[string]Counters{"alice": {Up: 1}})); err != nil {
		t.Fatal(err)
	}
	data, err := encode(j.state)
	if err != nil {
		t.Fatal(err)
	}
	edited := bytes.Replace(data, []byte(`"last_seen":{"alice":{"up":1,`), []byte(`"last_seen":{"alice":{"up":7,`), 1)
	if bytes.Equal(edited, data) {
		t.Fatal("test edit did not apply")
	}
	if _, err := decode(edited); !errors.Is(err, ErrCorrupt) {
		t.Fatalf("edited counter accepted: %v", err)
	}
}

func flip(data []byte, at int) []byte {
	out := append([]byte(nil), data...)
	if out[at] == '1' {
		out[at] = '2'
	} else {
		out[at] = '1'
	}
	return out
}

func TestDecodeRejectsInconsistentState(t *testing.T) {
	for name, mutate := range map[string]func(*state){
		"pending at or above next": func(s *state) { s.Pending[0].Seq = s.NextSeq },
		"pending not after ack":    func(s *state) { s.Acked = s.Pending[0].Seq },
		"foreign node":             func(s *state) { s.Pending[0].Node = "other" },
		"no node":                  func(s *state) { s.Node = "" },
		"instance without epoch":   func(s *state) { s.Epoch = 0 },
		"revoking not authorized":  func(s *state) { s.Revoking["bob"] = true },
	} {
		_, j := started(t, "alice")
		if _, err := j.Collect(reading("i1", map[string]Counters{"alice": {Up: 1}})); err != nil {
			t.Fatal(err)
		}
		s := j.state.clone()
		mutate(s)
		data, err := encode(s)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := decode(data); !errors.Is(err, ErrCorrupt) {
			t.Fatalf("%s accepted: %v", name, err)
		}
	}
}
