package auth

import (
	"context"
	"errors"
	"fmt"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	panelcrypto "github.com/1mishots/mimas/panel/internal/crypto"
)

// ADR-0028 with the owner's clarifications: every attempt looks at both
// acting key versions and merges them atomically; the lock and the
// failures kept under the old key survive; a success clears both; only the
// current version is written, so logins during a rotation lose nothing.

type throttleEnv struct {
	s     *Service
	app   *pgxpool.Pool
	owner *pgxpool.Pool
	ring  *panelcrypto.Ring
}

func newThrottleEnv(t *testing.T, wrap func(ThrottleKeys) ThrottleKeys) throttleEnv {
	t.Helper()
	app, owner := migratedPools(t)
	ring := testRing(t, app)
	var keys ThrottleKeys = ring
	if wrap != nil {
		keys = wrap(ring)
	}
	s, err := NewService(app, fast, DefaultPolicy(), keys)
	if err != nil {
		t.Fatal(err)
	}
	setUp(t, s)
	return throttleEnv{s: s, app: app, owner: owner, ring: ring}
}

func (e throttleEnv) keys(t *testing.T) []panelcrypto.ThrottleKey {
	t.Helper()
	keys, err := e.ring.LoginThrottleKeys(testCtx(t), "admin")
	if err != nil {
		t.Fatal(err)
	}
	return keys
}

// counter writes a counter of "admin" under any version, as a panel did
// before the switch or as a parallel attempt did; the database lets the
// application write only the current version, so the owner switches that
// guard off for one statement. Ages are in the past, lock in the future.
func (e throttleEnv) counter(t *testing.T, key panelcrypto.ThrottleKey, failures int, windowAge, lockFor time.Duration) {
	t.Helper()
	var lock any
	if lockFor > 0 {
		lock = fmt.Sprintf("%d seconds", int64(lockFor.Seconds()))
	}
	err := pgx.BeginFunc(testCtx(t), e.owner, func(tx pgx.Tx) error {
		if _, err := tx.Exec(testCtx(t), `ALTER TABLE mimas.login_throttle DISABLE TRIGGER login_throttle_current_version`); err != nil {
			return err
		}
		if _, err := tx.Exec(testCtx(t), `INSERT INTO mimas.login_throttle (key_version, name_key, failures, window_started_at, locked_until, last_failure_at)
			VALUES ($1, $2, $3, now() - $4::interval, now() + $5::interval, now() - $4::interval)
			ON CONFLICT (key_version, name_key) DO UPDATE SET failures = EXCLUDED.failures, window_started_at = EXCLUDED.window_started_at,
				locked_until = EXCLUDED.locked_until, last_failure_at = EXCLUDED.last_failure_at`,
			key.Version, key.Key, failures, fmt.Sprintf("%d seconds", int64(windowAge.Seconds())), lock); err != nil {
			return err
		}
		_, err := tx.Exec(testCtx(t), `ALTER TABLE mimas.login_throttle ENABLE TRIGGER login_throttle_current_version`)
		return err
	})
	if err != nil {
		t.Fatal(err)
	}
}

type counterRow struct {
	exists    bool
	failures  int
	windowAge time.Duration
	lockLeft  time.Duration
	locked    bool
}

func (e throttleEnv) row(t *testing.T, key panelcrypto.ThrottleKey) counterRow {
	t.Helper()
	var r counterRow
	var window, lock float64
	err := e.owner.QueryRow(testCtx(t), `SELECT failures, extract(epoch FROM now() - window_started_at)::float8,
		coalesce(extract(epoch FROM locked_until - now())::float8, 0), coalesce(locked_until > now(), false)
		FROM mimas.login_throttle WHERE key_version = $1 AND name_key = $2`, key.Version, key.Key).Scan(&r.failures, &window, &lock, &r.locked)
	if errors.Is(err, pgx.ErrNoRows) {
		return r
	}
	if err != nil {
		t.Fatal(err)
	}
	r.exists = true
	r.windowAge = time.Duration(window * float64(time.Second))
	r.lockLeft = time.Duration(lock * float64(time.Second))
	return r
}

func lockedFor(t *testing.T, err error) time.Duration {
	t.Helper()
	var locked *LockedError
	if !errors.As(err, &locked) {
		t.Fatalf("want a lock, got %v", err)
	}
	return locked.RetryAfter
}

// backdateKey moves a login-throttle version's creation into the past (the
// database forbids it to everybody but the owner with the guard off).
func (e throttleEnv) backdateKey(t *testing.T, version int64, age time.Duration) {
	t.Helper()
	err := pgx.BeginFunc(testCtx(t), e.owner, func(tx pgx.Tx) error {
		if _, err := tx.Exec(testCtx(t), `ALTER TABLE mimas.encryption_keys DISABLE TRIGGER encryption_keys_login_throttle`); err != nil {
			return err
		}
		if _, err := tx.Exec(testCtx(t), `UPDATE mimas.encryption_keys SET created_at = now() - $1::interval
			WHERE purpose = 'login-throttle' AND version = $2`, fmt.Sprintf("%d seconds", int64(age.Seconds())), version); err != nil {
			return err
		}
		_, err := tx.Exec(testCtx(t), `ALTER TABLE mimas.encryption_keys ENABLE TRIGGER encryption_keys_login_throttle`)
		return err
	})
	if err != nil {
		t.Fatal(err)
	}
}

func TestALockUnderSHA256SurvivesTheSwitch(t *testing.T) {
	e := newThrottleEnv(t, nil)
	keys := e.keys(t)
	if len(keys) != 2 || keys[1].Version != 0 {
		t.Fatalf("versions during the switch: %v", keys)
	}
	e.counter(t, keys[1], 6, time.Minute, 10*time.Minute)
	_, err := e.s.Login(testCtx(t), "admin", password)
	if left := lockedFor(t, err); left < 9*time.Minute || left > 10*time.Minute {
		t.Fatalf("lock left %s, want the old lock's ~10m", left)
	}
	if e.row(t, keys[1]).exists {
		t.Fatal("the SHA-256 counter stayed beside the HMAC one")
	}
	if r := e.row(t, keys[0]); !r.locked || r.failures < 7 {
		t.Fatalf("HMAC counter %+v", r)
	}
}

// Clarification 1: the old version is checked on every attempt, even when
// the current counter already exists (a parallel attempt may have written
// the old one later).
func TestBothVersionsAreCheckedEvenWhenTheCurrentCounterExists(t *testing.T) {
	e := newThrottleEnv(t, nil)
	keys := e.keys(t)
	if _, err := e.s.Login(testCtx(t), "admin", "wrong"); !errors.Is(err, ErrInvalidCredentials) {
		t.Fatal(err)
	}
	if !e.row(t, keys[0]).exists {
		t.Fatal("no current counter")
	}
	e.counter(t, keys[1], 6, time.Minute, 10*time.Minute)
	_, err := e.s.Login(testCtx(t), "admin", password)
	if left := lockedFor(t, err); left < 9*time.Minute {
		t.Fatalf("lock left %s", left)
	}
	if e.row(t, keys[1]).exists {
		t.Fatal("the old counter was not merged")
	}
}

func TestFailuresOfBothVersionsAddUp(t *testing.T) {
	e := newThrottleEnv(t, nil)
	keys := e.keys(t)
	for range 2 {
		if _, err := e.s.Login(testCtx(t), "admin", "wrong"); !errors.Is(err, ErrInvalidCredentials) {
			t.Fatal(err)
		}
	}
	if _, err := e.app.Exec(testCtx(t), `UPDATE mimas.login_throttle SET window_started_at = now() - interval '2 minutes'`); err != nil {
		t.Fatal(err)
	}
	e.counter(t, keys[1], 2, 10*time.Minute, 0)
	if _, err := e.s.Login(testCtx(t), "admin", "wrong"); !errors.Is(err, ErrInvalidCredentials) {
		t.Fatalf("attempt 5 of 5: %v", err)
	}
	r := e.row(t, keys[0])
	if r.failures != 5 || r.windowAge < 9*time.Minute || e.row(t, keys[1]).exists {
		t.Fatalf("merged counter %+v", r)
	}
	if _, err := e.s.Login(testCtx(t), "admin", password); err == nil {
		t.Fatal("the sixth attempt passed: old failures were lost")
	} else {
		lockedFor(t, err)
	}
}

func TestTheLaterLockWinsAndExpiredCountersAreDropped(t *testing.T) {
	t.Run("later lock", func(t *testing.T) {
		e := newThrottleEnv(t, nil)
		keys := e.keys(t)
		e.counter(t, keys[0], 6, time.Minute, 5*time.Minute)
		e.counter(t, keys[1], 6, time.Minute, 12*time.Minute)
		_, err := e.s.Login(testCtx(t), "admin", password)
		if left := lockedFor(t, err); left < 11*time.Minute {
			t.Fatalf("lock left %s, want the later one", left)
		}
	})
	t.Run("earlier lock", func(t *testing.T) {
		e := newThrottleEnv(t, nil)
		keys := e.keys(t)
		e.counter(t, keys[0], 6, time.Minute, 12*time.Minute)
		e.counter(t, keys[1], 6, time.Minute, 5*time.Minute)
		_, err := e.s.Login(testCtx(t), "admin", password)
		if left := lockedFor(t, err); left < 11*time.Minute {
			t.Fatalf("lock left %s, want the later one", left)
		}
	})
	t.Run("expired old counter", func(t *testing.T) {
		e := newThrottleEnv(t, nil)
		keys := e.keys(t)
		e.counter(t, keys[0], 1, time.Minute, 0)
		e.counter(t, keys[1], 4, 20*time.Minute, 0)
		if _, err := e.s.Login(testCtx(t), "admin", "wrong"); !errors.Is(err, ErrInvalidCredentials) {
			t.Fatal(err)
		}
		if r := e.row(t, keys[0]); r.failures != 2 || e.row(t, keys[1]).exists {
			t.Fatalf("counter %+v: an expired old window must not count", r)
		}
	})
	t.Run("expired current counter", func(t *testing.T) {
		e := newThrottleEnv(t, nil)
		keys := e.keys(t)
		e.counter(t, keys[0], 4, 20*time.Minute, 0)
		e.counter(t, keys[1], 3, time.Minute, 0)
		if _, err := e.s.Login(testCtx(t), "admin", "wrong"); !errors.Is(err, ErrInvalidCredentials) {
			t.Fatal(err)
		}
		if r := e.row(t, keys[0]); r.failures != 4 || r.windowAge > 2*time.Minute {
			t.Fatalf("counter %+v: the old counter replaces an expired current one", r)
		}
	})
}

// hookedKeys calls a hook with the number of each key request (a login asks
// before counting and again before its success transaction).
type hookedKeys struct {
	inner ThrottleKeys
	calls atomic.Int32
	hook  func(call int32)
}

func (h *hookedKeys) LoginThrottleKeys(ctx context.Context, username string) ([]panelcrypto.ThrottleKey, error) {
	keys, err := h.inner.LoginThrottleKeys(ctx, username)
	if h.hook != nil {
		h.hook(h.calls.Add(1))
	}
	return keys, err
}

func TestASuccessfulLoginClearsBothVersions(t *testing.T) {
	hooked := &hookedKeys{}
	e := newThrottleEnv(t, func(inner ThrottleKeys) ThrottleKeys { hooked.inner = inner; return hooked })
	keys := e.keys(t)
	hooked.hook = func(call int32) {
		if call == 2 { // after the attempt is counted, before the success
			e.counter(t, keys[1], 3, time.Minute, 0)
		}
	}
	if _, err := e.s.Login(testCtx(t), "admin", password); err != nil {
		t.Fatal(err)
	}
	if e.row(t, keys[0]).exists || e.row(t, keys[1]).exists {
		t.Fatal("a successful login left a counter of the name")
	}
}

// staleOnce answers the first request with keys from before a rotation.
type staleOnce struct {
	inner ThrottleKeys
	stale []panelcrypto.ThrottleKey
	calls atomic.Int32
}

func (s *staleOnce) LoginThrottleKeys(ctx context.Context, username string) ([]panelcrypto.ThrottleKey, error) {
	if s.calls.Add(1) == 1 {
		return s.stale, nil
	}
	return s.inner.LoginThrottleKeys(ctx, username)
}

func retireVersion0(t *testing.T, e throttleEnv) {
	t.Helper()
	e.backdateKey(t, 1, panelcrypto.ThrottleTransition+time.Minute)
	if n, err := e.ring.RetireLoginThrottle(testCtx(t)); err != nil || n != 1 {
		t.Fatalf("retire version 0: %d %v", n, err)
	}
}

func TestAnAttemptWithKeysFromBeforeARotationIsCountedAgain(t *testing.T) {
	stale := &staleOnce{}
	e := newThrottleEnv(t, func(inner ThrottleKeys) ThrottleKeys { stale.inner = inner; return stale })
	retireVersion0(t, e)
	stale.stale = e.keys(t)
	if err := e.ring.RotateDEK(testCtx(t), "login-throttle"); err != nil {
		t.Fatal(err)
	}
	if _, err := e.s.Login(testCtx(t), "admin", "wrong"); !errors.Is(err, ErrInvalidCredentials) {
		t.Fatalf("an attempt with keys from before the rotation: %v", err)
	}
	if stale.calls.Load() < 2 {
		t.Fatal("the attempt was not repeated with the new keys")
	}
	now := e.keys(t)
	if now[0].Version != 2 || e.row(t, now[0]).failures != 1 || e.row(t, stale.stale[0]).exists {
		t.Fatalf("counters after the rotation: current %+v", e.row(t, now[0]))
	}
}

// gatedKeys holds the first `hold` key requests until release closes, so
// those attempts carry keys from before the rotation.
type gatedKeys struct {
	inner   ThrottleKeys
	mu      sync.Mutex
	hold    int
	held    int
	waiting chan struct{}
	release chan struct{}
	calls   atomic.Int32
}

func (g *gatedKeys) LoginThrottleKeys(ctx context.Context, username string) ([]panelcrypto.ThrottleKey, error) {
	g.calls.Add(1)
	keys, err := g.inner.LoginThrottleKeys(ctx, username)
	g.mu.Lock()
	wait := g.held < g.hold
	if wait {
		g.held++
	}
	g.mu.Unlock()
	if wait {
		g.waiting <- struct{}{}
		<-g.release
	}
	return keys, err
}

func TestParallelLoginsDuringARotationLoseNoAttempt(t *testing.T) {
	const attempts, stale = 24, 8
	gate := &gatedKeys{hold: stale, waiting: make(chan struct{}, stale), release: make(chan struct{})}
	e := newThrottleEnv(t, func(inner ThrottleKeys) ThrottleKeys { gate.inner = inner; return gate })
	retireVersion0(t, e)
	results := make(chan error, attempts)
	var wg sync.WaitGroup
	for range attempts {
		wg.Add(1)
		go func() {
			defer wg.Done()
			_, err := e.s.Login(testCtx(t), "admin", "wrong")
			results <- err
		}()
	}
	for range stale {
		<-gate.waiting
	}
	if err := e.ring.RotateDEK(testCtx(t), "login-throttle"); err != nil {
		t.Fatal(err)
	}
	close(gate.release)
	wg.Wait()
	close(results)
	checked, locked := 0, 0
	for err := range results {
		var l *LockedError
		switch {
		case errors.Is(err, ErrInvalidCredentials):
			checked++
		case errors.As(err, &l):
			locked++
		default:
			t.Errorf("unexpected result: %v", err)
		}
	}
	if checked > DefaultPolicy().MaxFailures || checked+locked != attempts {
		t.Fatalf("%d passwords checked, %d locked: the limit was passed", checked, locked)
	}
	after := e.keys(t)
	if after[0].Version != 2 || after[1].Version != 1 {
		t.Fatalf("versions %v", after)
	}
	total := e.row(t, after[0]).failures + e.row(t, after[1]).failures
	if total != attempts {
		t.Fatalf("%d attempts counted of %d", total, attempts)
	}
	if gate.calls.Load() < attempts+stale {
		t.Fatalf("%d key requests: the stale attempts were not repeated", gate.calls.Load())
	}
}

func TestThePolicyMustFitTheTransitionWindow(t *testing.T) {
	pool := migratedPool(t)
	for name, change := range map[string]func(*Policy){
		"lockout":   func(p *Policy) { p.Lockout = 26 * time.Hour },
		"window":    func(p *Policy) { p.FailureWindow = 26 * time.Hour },
		"retention": func(p *Policy) { p.ThrottleRetention = 25 * time.Hour },
	} {
		p := DefaultPolicy()
		change(&p)
		if _, err := NewService(pool, fast, p, nil); err == nil {
			t.Errorf("%s: a policy longer than the key transition accepted", name)
		}
	}
}

func TestLoginWithoutCounterKeysFailsClosed(t *testing.T) {
	pool := migratedPool(t)
	setUp(t, newTestService(t, pool, DefaultPolicy()))
	s, err := NewService(pool, fast, DefaultPolicy(), nil)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := s.Login(testCtx(t), "admin", password); err == nil {
		t.Fatal("logged in without counter keys")
	}
	if n := count(t, pool, `SELECT count(*) FROM mimas.admin_sessions`); n != 0 {
		t.Fatalf("%d sessions", n)
	}
}
