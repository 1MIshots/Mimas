// Package journal is an A0-01/06 experiment: a node-side accounting journal
// that durably records cumulative engine counters before anything is sent to
// the panel, and a panel model that ingests idempotently. It is not the
// production Agent; the root module stays stdlib-only and nothing imports it.
//
// Protocol (ACCOUNTING-REPORT.md "Границы для будущего Agent"):
//  1. Agent persists StartInstance(id, users) before starting the engine; a new
//     engine instance opens a new counter epoch from zero. Every user that the
//     old instance could serve gets a "lost" marker: bytes after its last
//     durable reading are unknown and must never be returned as free quota.
//  2. Collect reads cumulative counters read-only (never reset), computes the
//     delta against the durable last-seen value of the same instance, and
//     persists the new last-seen together with the pending batch before
//     returning it. A crash before the save loses nothing: the engine counter
//     still holds the bytes and the next delta includes them.
//  3. The panel stores a batch idempotently by (node, seq) and acknowledges
//     only after its durable write; the node drops batches only on ACK.
//  4. Revocation: BeginRevoke is persisted before rmu; after confirmed rmu,
//     Finalize records a final batch (always, even with zero delta). Re-add of
//     the same email is refused until then and continues the same epoch.
package journal

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"sort"
)

var (
	ErrNoState         = errors.New("journal state does not exist")
	ErrExists          = errors.New("journal state already exists")
	ErrCorrupt         = errors.New("journal state is corrupt or inconsistent")
	ErrUnknownInstance = errors.New("reading is not from the current engine instance")
	ErrRegressed       = errors.New("cumulative counter decreased within one engine instance")
	ErrMissingCounter  = errors.New("known counter is absent; absent is not zero")
	ErrAckBeyond       = errors.New("acknowledgement beyond the issued sequence")
	ErrBacklog         = errors.New("pending queue is full; counters stay in the engine")
	ErrNotAuthorized   = errors.New("user is not authorized on this instance")
	ErrNotRevoking     = errors.New("final reading requires a persisted revoke")
	ErrRevokePending   = errors.New("revoke of this user is not finalized")
)

// Batch kinds.
const (
	KindUsage = "usage"
	KindFinal = "final" // last reading after a confirmed revoke
	KindLost  = "lost"  // epoch ended without a durable final reading: tail unknown
)

const formatVersion = 2 // 2: authorization leases and local events

// DefaultMaxPending bounds the node queue (§2.1 bounded queues).
const DefaultMaxPending = 4096

// Counters are cumulative bytes of one user inside one engine instance.
type Counters struct {
	Up   uint64 `json:"up"`
	Down uint64 `json:"down"`
}

// Reading is a read-only snapshot of user counters of one engine instance.
type Reading struct {
	Instance string
	Users    map[string]Counters
}

// Batch is one durable usage record; (Node, Seq) is unique.
type Batch struct {
	Node     string `json:"node"`
	Instance string `json:"instance"`
	Epoch    uint64 `json:"counter_epoch"`
	Seq      uint64 `json:"seq"`
	User     string `json:"user"`
	Kind     string `json:"kind"`
	Up       uint64 `json:"up"`
	Down     uint64 `json:"down"`
	CumUp    uint64 `json:"cum_up"`
	CumDown  uint64 `json:"cum_down"`
}

// Store keeps the latest durable state bytes atomically.
type Store interface {
	Create([]byte) error
	Load() ([]byte, error)
	Save([]byte) error
}

type state struct {
	Format     int                 `json:"format"`
	Node       string              `json:"node"`
	Instance   string              `json:"instance"`
	Epoch      uint64              `json:"counter_epoch"`
	NextSeq    uint64              `json:"next_seq"`
	Acked      uint64              `json:"acked"`
	Authorized map[string]bool     `json:"authorized"`
	Revoking   map[string]bool     `json:"revoking"`
	LastSeen   map[string]Counters `json:"last_seen"`
	Pending    []Batch             `json:"pending"`
	Leases     map[string]Lease    `json:"leases"`
	Events     []Event             `json:"events"`
	// EventsTruncated records that the bounded event log dropped entries.
	EventsTruncated bool `json:"events_truncated"`
}

func (s *state) clone() *state {
	c := *s
	c.Authorized = copyMap(s.Authorized)
	c.Revoking = copyMap(s.Revoking)
	c.LastSeen = copyMap(s.LastSeen)
	c.Pending = append([]Batch{}, s.Pending...)
	c.Leases = copyMap(s.Leases)
	c.Events = append([]Event{}, s.Events...)
	return &c
}

func copyMap[V any](m map[string]V) map[string]V {
	c := make(map[string]V, len(m))
	for k, v := range m {
		c[k] = v
	}
	return c
}

func (s *state) issue(user, kind string, delta, cum Counters) Batch {
	b := Batch{Node: s.Node, Instance: s.Instance, Epoch: s.Epoch, Seq: s.NextSeq, User: user, Kind: kind,
		Up: delta.Up, Down: delta.Down, CumUp: cum.Up, CumDown: cum.Down}
	s.NextSeq++
	s.Pending = append(s.Pending, b)
	return b
}

type envelope struct {
	SHA256 string          `json:"sha256"`
	State  json.RawMessage `json:"state"`
}

func encode(s *state) ([]byte, error) {
	raw, err := json.Marshal(s)
	if err != nil {
		return nil, err
	}
	sum := sha256.Sum256(raw)
	return json.Marshal(envelope{SHA256: hex.EncodeToString(sum[:]), State: raw})
}

func strictUnmarshal(data []byte, target any) error {
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(target); err != nil {
		return err
	}
	if decoder.More() {
		return errors.New("trailing data")
	}
	return nil
}

func decode(data []byte) (*state, error) {
	var e envelope
	if err := strictUnmarshal(data, &e); err != nil {
		return nil, fmt.Errorf("%w: %v", ErrCorrupt, err)
	}
	sum := sha256.Sum256(e.State)
	if hex.EncodeToString(sum[:]) != e.SHA256 {
		return nil, fmt.Errorf("%w: checksum mismatch", ErrCorrupt)
	}
	var s state
	if err := strictUnmarshal(e.State, &s); err != nil {
		return nil, fmt.Errorf("%w: %v", ErrCorrupt, err)
	}
	if err := s.validate(); err != nil {
		return nil, fmt.Errorf("%w: %v", ErrCorrupt, err)
	}
	return &s, nil
}

func (s *state) validate() error {
	switch {
	case s.Format != formatVersion:
		return errors.New("unsupported format")
	case s.Node == "":
		return errors.New("node identity missing")
	case s.NextSeq == 0 || s.Acked >= s.NextSeq:
		return errors.New("sequence out of range")
	case (s.Instance == "") != (s.Epoch == 0):
		return errors.New("instance and epoch disagree")
	case s.Authorized == nil || s.Revoking == nil || s.LastSeen == nil || s.Leases == nil:
		return errors.New("missing maps")
	}
	for u := range s.Revoking {
		if !s.Authorized[u] {
			return errors.New("revoking user is not authorized")
		}
	}
	previous := s.Acked
	for _, b := range s.Pending {
		if b.Node != s.Node || b.Seq <= previous || b.Seq >= s.NextSeq {
			return errors.New("pending batch out of order or foreign")
		}
		previous = b.Seq
	}
	return nil
}

// Journal is the node-side accounting journal.
type Journal struct {
	store      Store
	state      *state
	MaxPending int
}

// Init creates an empty journal; it never overwrites an existing one.
func Init(store Store, node string) error {
	if node == "" {
		return errors.New("node identity required")
	}
	data, err := encode(&state{Format: formatVersion, Node: node, NextSeq: 1, Authorized: map[string]bool{},
		Revoking: map[string]bool{}, LastSeen: map[string]Counters{}, Pending: []Batch{},
		Leases: map[string]Lease{}, Events: []Event{}})
	if err != nil {
		return err
	}
	return store.Create(data)
}

// Open loads durable state. Missing or corrupt state is an error, never zero.
func Open(store Store) (*Journal, error) {
	data, err := store.Load()
	if err != nil {
		return nil, err
	}
	s, err := decode(data)
	if err != nil {
		return nil, err
	}
	return &Journal{store: store, state: s, MaxPending: DefaultMaxPending}, nil
}

// commit makes next durable, then visible. On failure nothing advances.
func (j *Journal) commit(next *state) error {
	data, err := encode(next)
	if err != nil {
		return err
	}
	if err := j.store.Save(data); err != nil {
		return err
	}
	j.state = next
	return nil
}

func sortedKeys[V any](m map[string]V) []string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	return keys
}

// StartInstance is persisted before the engine starts with exactly users.
func (j *Journal) StartInstance(id string, users []string) ([]Batch, error) {
	if id == "" || id == j.state.Instance {
		return nil, ErrUnknownInstance
	}
	for _, u := range users {
		if j.state.Revoking[u] {
			return nil, fmt.Errorf("%w: %s", ErrRevokePending, u)
		}
	}
	next := j.state.clone()
	var lost []Batch
	if next.Instance != "" {
		// Revoking users stay authorized until Finalize (validated on load),
		// so this also marks an unfinished revoke as an unknown final.
		for _, u := range sortedKeys(next.Authorized) {
			lost = append(lost, next.issue(u, KindLost, Counters{}, next.LastSeen[u]))
		}
	}
	next.Epoch++
	next.Instance = id
	next.LastSeen = map[string]Counters{}
	next.Revoking = map[string]bool{}
	next.Authorized = map[string]bool{}
	for _, u := range users {
		next.Authorized[u] = true
	}
	if err := j.commit(next); err != nil {
		return nil, err
	}
	return lost, nil
}

func delta(prev, cur Counters) (Counters, error) {
	if cur.Up < prev.Up || cur.Down < prev.Down {
		return Counters{}, ErrRegressed
	}
	return Counters{Up: cur.Up - prev.Up, Down: cur.Down - prev.Down}, nil
}

// Collect records new bytes of every user in a read-only reading.
func (j *Journal) Collect(r Reading) ([]Batch, error) {
	if r.Instance == "" || r.Instance != j.state.Instance {
		return nil, ErrUnknownInstance
	}
	// Refuse before reading when the queue is full; one reading may add a
	// batch per user, so an empty queue always makes progress.
	if len(j.state.Pending) >= j.MaxPending {
		return nil, ErrBacklog
	}
	next := j.state.clone()
	for u := range next.LastSeen {
		if _, ok := r.Users[u]; !ok {
			return nil, fmt.Errorf("%w: %s", ErrMissingCounter, u)
		}
	}
	var out []Batch
	for _, u := range sortedKeys(r.Users) {
		cur := r.Users[u]
		d, err := delta(next.LastSeen[u], cur)
		if err != nil {
			return nil, fmt.Errorf("%w: %s", err, u)
		}
		next.LastSeen[u] = cur
		if d != (Counters{}) {
			out = append(out, next.issue(u, KindUsage, d, cur))
		}
	}
	if err := j.commit(next); err != nil {
		return nil, err
	}
	return out, nil
}

// Ack drops batches the panel stored durably.
func (j *Journal) Ack(seq uint64) error {
	if seq >= j.state.NextSeq {
		return ErrAckBeyond
	}
	if seq <= j.state.Acked {
		return nil
	}
	next := j.state.clone()
	keep := []Batch{}
	for _, b := range next.Pending {
		if b.Seq > seq {
			keep = append(keep, b)
		}
	}
	next.Pending = keep
	next.Acked = seq
	return j.commit(next)
}

// Authorize is persisted before the engine adds the user (adu).
func (j *Journal) Authorize(user string) error {
	if j.state.Revoking[user] {
		return ErrRevokePending
	}
	next := j.state.clone()
	next.Authorized[user] = true
	return j.commit(next)
}

// BeginRevoke is persisted before rmu.
func (j *Journal) BeginRevoke(user string) error {
	if j.state.Revoking[user] {
		return nil
	}
	if !j.state.Authorized[user] {
		return ErrNotAuthorized
	}
	next := j.state.clone()
	next.Revoking[user] = true
	return j.commit(next)
}

// Finalize records the final reading after rmu is confirmed for user.
func (j *Journal) Finalize(user string, r Reading) (Batch, error) {
	if !j.state.Revoking[user] {
		return Batch{}, ErrNotRevoking
	}
	if r.Instance != j.state.Instance {
		return Batch{}, ErrUnknownInstance
	}
	if len(j.state.Pending) >= j.MaxPending {
		return Batch{}, ErrBacklog
	}
	prev, known := j.state.LastSeen[user]
	cur, present := r.Users[user]
	if known && !present {
		return Batch{}, ErrMissingCounter
	}
	d, err := delta(prev, cur)
	if err != nil {
		return Batch{}, err
	}
	next := j.state.clone()
	if present { // an engine registers a user counter only on first traffic
		next.LastSeen[user] = cur
	}
	b := next.issue(user, KindFinal, d, cur)
	delete(next.Revoking, user)
	delete(next.Authorized, user)
	if err := j.commit(next); err != nil {
		return Batch{}, err
	}
	return b, nil
}

// CanReadd reports whether the same email may be added again.
func (j *Journal) CanReadd(user string) bool { return !j.state.Revoking[user] }

// Revoking lists users whose revoke must be resumed after a crash.
func (j *Journal) Revoking() []string { return sortedKeys(j.state.Revoking) }

// Pending returns batches not yet acknowledged.
func (j *Journal) Pending() []Batch { return append([]Batch(nil), j.state.Pending...) }

// LastSeen returns the durable last-seen counters of the current instance.
func (j *Journal) LastSeen() map[string]Counters { return copyMap(j.state.LastSeen) }

// Node returns the journal's node identity.
func (j *Journal) Node() string { return j.state.Node }

// Instance and Epoch identify the current engine instance and counter epoch.
func (j *Journal) Instance() string { return j.state.Instance }
func (j *Journal) Epoch() uint64    { return j.state.Epoch }

// Authorized lists users the current instance may serve.
func (j *Journal) Authorized() []string { return sortedKeys(j.state.Authorized) }

// NextSeq returns the next sequence number that will be issued.
func (j *Journal) NextSeq() uint64 { return j.state.NextSeq }
