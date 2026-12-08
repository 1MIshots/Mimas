package server

import (
	"container/heap"
	"errors"
	"net/netip"
	"sync"
	"time"
)

// MaxRateKeys bounds the keys one RateLimit remembers. A flood from many
// addresses must not fill the memory. Only fully refilled keys can be
// reclaimed when the table is full.
const MaxRateKeys = 4096

// RateLimit allows each key perMinute requests a minute, evenly refilled:
// up to perMinute at once, then one every minute/perMinute (ADR-0026 п. 12).
// It keeps for each key the time at which its bucket would be full again
// spent (the generic cell rate algorithm), in whole nanoseconds: the wait it
// answers has no rounding error.
type RateLimit struct {
	interval time.Duration // between two requests once the bucket is empty
	burst    time.Duration // (perMinute-1) intervals: the requests at once
	maxKeys  int
	now      func() time.Time

	mu      sync.Mutex
	keyed   map[string]*rateKey
	refills refillQueue // earliest full refill first
}

type rateKey struct {
	key   string
	tat   time.Time // when the bucket will be full
	index int       // index in refills
}

type refillQueue []*rateKey

func (q refillQueue) Len() int           { return len(q) }
func (q refillQueue) Less(i, j int) bool { return q[i].tat.Before(q[j].tat) }

func (q refillQueue) Swap(i, j int) {
	q[i], q[j] = q[j], q[i]
	q[i].index, q[j].index = i, j
}

func (q *refillQueue) Push(value any) {
	k := value.(*rateKey)
	k.index = len(*q)
	*q = append(*q, k)
}

func (q *refillQueue) Pop() any {
	last := len(*q) - 1
	k := (*q)[last]
	(*q)[last] = nil
	*q = (*q)[:last]
	return k
}

// NewRateLimit returns a limit of perMinute requests a minute for each key.
func NewRateLimit(perMinute int) (*RateLimit, error) {
	return newRateLimit(perMinute, MaxRateKeys, time.Now)
}

func newRateLimit(perMinute, maxKeys int, now func() time.Time) (*RateLimit, error) {
	if perMinute < 1 || maxKeys < 1 {
		return nil, errors.New("a rate limit needs at least one request a minute")
	}
	interval := time.Minute / time.Duration(perMinute)
	return &RateLimit{interval: interval, burst: time.Duration(perMinute-1) * interval, maxKeys: maxKeys, now: now,
		keyed: make(map[string]*rateKey)}, nil
}

// Take spends one request of key. It answers 0 when the request is
// allowed, otherwise how long until the next one is. A new key waits for a slot if
// every stored key has spent budget. A refused request
// spends nothing.
func (l *RateLimit) Take(key string) time.Duration {
	l.mu.Lock()
	defer l.mu.Unlock()
	now := l.now()
	k, seen := l.keyed[key]
	if !seen {
		if l.refills.Len() >= l.maxKeys {
			first := l.refills[0]
			if wait := first.tat.Sub(now); wait > 0 {
				return wait
			}
			heap.Pop(&l.refills)
			delete(l.keyed, first.key)
		}
		k = &rateKey{key: key, tat: now.Add(l.interval)}
		l.keyed[key] = k
		heap.Push(&l.refills, k)
		return 0
	}
	tat := k.tat
	if tat.Before(now) {
		tat = now
	}
	if ahead := tat.Sub(now); ahead > l.burst {
		return ahead - l.burst
	}
	k.tat = tat.Add(l.interval)
	heap.Fix(&l.refills, k.index)
	return 0
}

func (l *RateLimit) keys() int {
	l.mu.Lock()
	defer l.mu.Unlock()
	return len(l.keyed)
}

// AddressKey is the key of a client address: an IPv4 address itself, an
// IPv6 address its /64, which one client usually holds whole.
func AddressKey(ip netip.Addr) string {
	if ip.Is6() && !ip.Is4In6() {
		prefix, _ := ip.Prefix(64)
		return prefix.String()
	}
	return ip.String()
}
