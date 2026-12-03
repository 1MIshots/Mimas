package server

import (
	"container/list"
	"errors"
	"net/netip"
	"sync"
	"time"
)

// MaxRateKeys bounds the keys one RateLimit remembers. A flood from many
// addresses must not fill the memory; the least recently used key is
// forgotten first, so a key in steady use (the bot, the administrator) stays.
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

	mu    sync.Mutex
	keyed map[string]*list.Element
	order *list.List // of *rateKey; the front is the most recently used
}

type rateKey struct {
	key string
	tat time.Time // the theoretical arrival time of the next request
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
		keyed: map[string]*list.Element{}, order: list.New()}, nil
}

// Take spends one request of key. It answers 0 when the request is
// allowed, otherwise how long until the next one is; a refused request
// spends nothing.
func (l *RateLimit) Take(key string) time.Duration {
	l.mu.Lock()
	defer l.mu.Unlock()
	now := l.now()
	e, seen := l.keyed[key]
	if seen {
		l.order.MoveToFront(e)
	} else {
		if l.order.Len() >= l.maxKeys {
			oldest := l.order.Back()
			delete(l.keyed, oldest.Value.(*rateKey).key)
			l.order.Remove(oldest)
		}
		e = l.order.PushFront(&rateKey{key: key, tat: now})
		l.keyed[key] = e
	}
	k := e.Value.(*rateKey)
	tat := k.tat
	if tat.Before(now) {
		tat = now
	}
	if ahead := tat.Sub(now); ahead > l.burst {
		return ahead - l.burst
	}
	k.tat = tat.Add(l.interval)
	return 0
}

func (l *RateLimit) keys() int {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.order.Len()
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
