package journal

import (
	"errors"
	"sort"
)

var (
	ErrConflict = errors.New("sequence already stored with different content")
	ErrChain    = errors.New("cumulative counter chain mismatch")
)

type chainKey struct {
	node  string
	epoch uint64
	user  string
}

// Panel is an in-memory model of the panel ledger ingest. A real panel writes
// each applied batch in one database transaction and acknowledges afterwards.
type Panel struct {
	acked     map[string]uint64
	records   map[string]map[uint64]Batch
	cum       map[chainKey]Counters
	Totals    map[string]Counters
	Uncertain map[string]bool
}

func NewPanel() *Panel {
	return &Panel{acked: map[string]uint64{}, records: map[string]map[uint64]Batch{},
		cum: map[chainKey]Counters{}, Totals: map[string]Counters{}, Uncertain: map[string]bool{}}
}

// Records returns the applied batches of node in sequence order.
func (p *Panel) Records(node string) []Batch {
	out := make([]Batch, 0, len(p.records[node]))
	for seq := uint64(1); seq <= p.acked[node]; seq++ {
		out = append(out, p.records[node][seq])
	}
	return out
}

// Cum returns the last applied cumulative counters of a user in one epoch.
func (p *Panel) Cum(node string, epoch uint64, user string) Counters {
	return p.cum[chainKey{node, epoch, user}]
}

// Ingest applies batches in sequence order exactly once and returns the
// highest contiguous stored sequence of the node.
func (p *Panel) Ingest(batches []Batch) (uint64, error) {
	ordered := append([]Batch(nil), batches...)
	sort.SliceStable(ordered, func(a, b int) bool { return ordered[a].Seq < ordered[b].Seq })
	var node string
	for _, b := range ordered {
		node = b.Node
		if p.records[b.Node] == nil {
			p.records[b.Node] = map[uint64]Batch{}
		}
		acked := p.acked[b.Node]
		if b.Seq <= acked {
			if p.records[b.Node][b.Seq] != b {
				return acked, ErrConflict
			}
			continue
		}
		if b.Seq != acked+1 {
			break // gap: wait for an in-order resend
		}
		key := chainKey{b.Node, b.Epoch, b.User}
		last := p.cum[key]
		if b.Kind == KindLost && (b.Up != 0 || b.Down != 0) ||
			b.CumUp != last.Up+b.Up || b.CumDown != last.Down+b.Down {
			return acked, ErrChain
		}
		p.records[b.Node][b.Seq] = b
		p.cum[key] = Counters{Up: b.CumUp, Down: b.CumDown}
		total := p.Totals[b.User]
		p.Totals[b.User] = Counters{Up: total.Up + b.Up, Down: total.Down + b.Down}
		if b.Kind == KindLost {
			p.Uncertain[b.User] = true
		}
		p.acked[b.Node] = b.Seq
	}
	return p.acked[node], nil
}
