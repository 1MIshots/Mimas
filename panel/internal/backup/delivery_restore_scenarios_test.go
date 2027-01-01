package backup

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"sync"
	"sync/atomic"
	"testing"

	tokencrypto "github.com/1mishots/mimas/panel/internal/crypto"
)

// Independent integration scenarios use public synthetic metadata only.
// A suspender is not a send capability; these fixtures never open a network.
type restoreScenarioQueue struct {
	mu    sync.Mutex
	calls int
	hook  func(int) error
}

func (q *restoreScenarioQueue) Disable() error {
	q.mu.Lock()
	q.calls++
	n, hook := q.calls, q.hook
	q.mu.Unlock()
	if hook != nil {
		return hook(n)
	}
	return nil
}
func (q *restoreScenarioQueue) set(h func(int) error) { q.mu.Lock(); defer q.mu.Unlock(); q.hook = h }
func (q *restoreScenarioQueue) count() int            { q.mu.Lock(); defer q.mu.Unlock(); return q.calls }
func restoreScenarioNew(t *testing.T, q DeliveryQueueSuspender, probe settingsScenarioProber) *DeliveryRestoreBoundary {
	t.Helper()
	r, err := NewDeliveryRestoreBoundary(settingsScenarioAuthorizer(settingsScenarioAllow), probe, q)
	if err != nil {
		t.Fatal(err)
	}
	return r
}
func restoreScenarioMetadata(rev int64) DeliveryRestoreMetadata {
	return DeliveryRestoreMetadata{ChatID: 7001, TokenRef: settingsScenarioRef(rev)}
}
func restoreScenarioLoad(t *testing.T, r *DeliveryRestoreBoundary, m DeliveryRestoreMetadata) DeliveryPairVersion {
	t.Helper()
	v, err := r.Load(t.Context(), func(context.Context) (DeliveryRestoreMetadata, error) { return m, nil })
	if err != nil {
		t.Fatal(err)
	}
	if v == (DeliveryPairVersion{}) {
		t.Fatal("zero metadata marker")
	}
	return v
}
func restoreScenarioActive(t *testing.T, r *DeliveryRestoreBoundary) DeliveryPairVersion {
	t.Helper()
	v := restoreScenarioLoad(t, r, restoreScenarioMetadata(1))
	if err := r.Enable(t.Context(), v); err != nil {
		t.Fatal(err)
	}
	if !r.EnabledFor(v) {
		t.Fatal("explicit enable failed")
	}
	return v
}
func restoreScenarioNoOldPair(t *testing.T, r *DeliveryRestoreBoundary, v DeliveryPairVersion) {
	t.Helper()
	if r.EnabledFor(v) {
		t.Fatal("obsolete activation survived")
	}
	if _, err := r.Pair(v); err == nil {
		t.Fatal("obsolete marker still resolves")
	}
	if err := r.Enable(t.Context(), v); err == nil {
		t.Fatal("obsolete marker can activate")
	}
}

func TestDeliveryRestoreScenarioConstructorSuspendsWithoutLoadingOrProbing(t *testing.T) {
	q := &restoreScenarioQueue{}
	var probes atomic.Int64
	r := restoreScenarioNew(t, q, func(context.Context, DeliverySettingsPair) error { probes.Add(1); return nil })
	if q.count() != 1 || probes.Load() != 0 {
		t.Fatal("constructor performed unexpected lifecycle effects")
	}
	v := DeliveryPairVersion{1}
	restoreScenarioNoOldPair(t, r, v)
	if probes.Load() != 0 {
		t.Fatal("unbound enable reached probe")
	}
}

func TestDeliveryRestoreScenarioExactLoadAlwaysAllocatesDisabledFreshMarker(t *testing.T) {
	q := &restoreScenarioQueue{}
	var observed []DeliverySettingsPair
	r := restoreScenarioNew(t, q, func(_ context.Context, p DeliverySettingsPair) error { observed = append(observed, p); return nil })
	m := restoreScenarioMetadata(1)
	v := restoreScenarioLoad(t, r, m)
	p, err := r.Pair(v)
	if err != nil || p.Version != v || p.ChatID != m.ChatID || p.TokenRef != m.TokenRef {
		t.Fatal("mixed metadata binding")
	}
	if r.EnabledFor(v) || len(observed) != 0 {
		t.Fatal("load inherited activation or probed")
	}
	if err := r.Enable(t.Context(), v); err != nil {
		t.Fatal(err)
	}
	if len(observed) != 1 || observed[0] != p {
		t.Fatal("probe did not observe exact loaded pair")
	}
	next := restoreScenarioLoad(t, r, m)
	if next == v || r.EnabledFor(next) || len(observed) != 1 {
		t.Fatal("identical restored metadata reused activation")
	}
	restoreScenarioNoOldPair(t, r, v)
	if q.count() != 3 {
		t.Fatal("each reload did not suspend queue")
	}
}

func TestDeliveryRestoreScenarioSuspendsBeforeInvokingLoader(t *testing.T) {
	q := &restoreScenarioQueue{}
	r := restoreScenarioNew(t, q, func(context.Context, DeliverySettingsPair) error { return nil })
	old := restoreScenarioActive(t, r)
	entered, release := make(chan struct{}), make(chan struct{})
	q.set(func(int) error { close(entered); <-release; return nil })
	var calls atomic.Int64
	done := make(chan error, 1)
	go func() {
		_, err := r.Load(t.Context(), func(context.Context) (DeliveryRestoreMetadata, error) {
			calls.Add(1)
			return restoreScenarioMetadata(2), nil
		})
		done <- err
	}()
	settingsScenarioWait(t, entered)
	if r.EnabledFor(old) || calls.Load() != 0 {
		t.Fatal("metadata read before revocation and suspension")
	}
	close(release)
	if err := settingsScenarioWait(t, done); err != nil {
		t.Fatal(err)
	}
	if calls.Load() != 1 {
		t.Fatal("loader did not run once after suspension")
	}
}

func TestDeliveryRestoreScenarioSuspendFailureNeverReadsOrRestoresGrant(t *testing.T) {
	q := &restoreScenarioQueue{}
	r := restoreScenarioNew(t, q, func(context.Context, DeliverySettingsPair) error { return nil })
	old := restoreScenarioActive(t, r)
	q.set(func(int) error { return errors.New("synthetic-sensitive-suspender-detail") })
	var calls int
	v, err := r.Load(t.Context(), func(context.Context) (DeliveryRestoreMetadata, error) {
		calls++
		return restoreScenarioMetadata(2), nil
	})
	if !errors.Is(err, ErrDeliveryRestoreSuspend) || v != (DeliveryPairVersion{}) || calls != 0 {
		t.Fatal("failed suspension reached metadata publication")
	}
	if strings.Contains(fmt.Sprint(err), "synthetic-sensitive") {
		t.Fatal("provider error escaped")
	}
	restoreScenarioNoOldPair(t, r, old)
}

func TestDeliveryRestoreScenarioLoaderFailuresRemainUnbound(t *testing.T) {
	cases := []struct {
		name   string
		loader DeliveryRestoreLoader
	}{
		{"error", func(context.Context) (DeliveryRestoreMetadata, error) {
			return restoreScenarioMetadata(1), errors.New("synthetic-sensitive-loader-detail")
		}},
		{"empty", func(context.Context) (DeliveryRestoreMetadata, error) { return DeliveryRestoreMetadata{}, nil }},
		{"invalid chat", func(context.Context) (DeliveryRestoreMetadata, error) {
			m := restoreScenarioMetadata(1)
			m.ChatID = -7001
			return m, nil
		}},
		{"zero revision", func(context.Context) (DeliveryRestoreMetadata, error) { m := restoreScenarioMetadata(0); return m, nil }},
		{"invalid ref", func(context.Context) (DeliveryRestoreMetadata, error) {
			m := restoreScenarioMetadata(1)
			m.TokenRef = tokencrypto.TelegramTokenRef{ID: "not-a-row", Revision: 1}
			return m, nil
		}},
		{"nil loader", nil},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			q := &restoreScenarioQueue{}
			r := restoreScenarioNew(t, q, func(context.Context, DeliverySettingsPair) error { return nil })
			old := restoreScenarioActive(t, r)
			v, err := r.Load(t.Context(), tc.loader)
			if err == nil || v != (DeliveryPairVersion{}) {
				t.Fatal("invalid load published binding")
			}
			if strings.Contains(fmt.Sprint(err), "synthetic-sensitive") {
				t.Fatal("loader error escaped")
			}
			restoreScenarioNoOldPair(t, r, old)
		})
	}
}

func TestDeliveryRestoreScenarioCanceledReadCannotPublish(t *testing.T) {
	q := &restoreScenarioQueue{}
	r := restoreScenarioNew(t, q, func(context.Context, DeliverySettingsPair) error { return nil })
	old := restoreScenarioActive(t, r)
	started, release := make(chan struct{}), make(chan struct{})
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	done := make(chan error, 1)
	go func() {
		v, err := r.Load(ctx, func(context.Context) (DeliveryRestoreMetadata, error) {
			close(started)
			<-release
			return restoreScenarioMetadata(2), nil
		})
		if v != (DeliveryPairVersion{}) {
			done <- errors.New("canceled read returned marker")
			return
		}
		done <- err
	}()
	settingsScenarioWait(t, started)
	cancel()
	close(release)
	if err := settingsScenarioWait(t, done); err == nil {
		t.Fatal("canceled metadata read succeeded")
	}
	restoreScenarioNoOldPair(t, r, old)
}

func TestDeliveryRestoreScenarioResetRetainsFenceUntilLateLoaderSettles(t *testing.T) {
	q := &restoreScenarioQueue{}
	r := restoreScenarioNew(t, q, func(context.Context, DeliverySettingsPair) error { return nil })
	started, release := make(chan struct{}), make(chan struct{})
	var readCtx context.Context
	done := make(chan error, 1)
	go func() {
		_, err := r.Load(t.Context(), func(ctx context.Context) (DeliveryRestoreMetadata, error) {
			readCtx = ctx
			close(started)
			<-release
			return restoreScenarioMetadata(1), nil
		})
		done <- err
	}()
	settingsScenarioWait(t, started)
	if err := r.Reset(); err != nil {
		t.Fatal(err)
	}
	if readCtx.Err() == nil {
		t.Fatal("reset did not cancel pending metadata read")
	}
	var called bool
	if _, err := r.Load(t.Context(), func(context.Context) (DeliveryRestoreMetadata, error) {
		called = true
		return restoreScenarioMetadata(2), nil
	}); !errors.Is(err, ErrActivationBusy) || called {
		t.Fatal("stale read fence bypassed")
	}
	close(release)
	if err := settingsScenarioWait(t, done); err == nil {
		t.Fatal("late metadata result rebound after reset")
	}
	v := restoreScenarioLoad(t, r, restoreScenarioMetadata(2))
	if r.EnabledFor(v) {
		t.Fatal("explicit reconciliation autoenabled")
	}
	p, err := r.Pair(v)
	if err != nil || p.TokenRef.Revision != 2 {
		t.Fatal("explicit reconciliation did not bind current reference")
	}
}

func TestDeliveryRestoreScenarioLateProbeCannotUndoReset(t *testing.T) {
	q := &restoreScenarioQueue{}
	started, release := make(chan struct{}), make(chan struct{})
	r := restoreScenarioNew(t, q, func(context.Context, DeliverySettingsPair) error { close(started); <-release; return nil })
	old := restoreScenarioLoad(t, r, restoreScenarioMetadata(1))
	done := make(chan error, 1)
	go func() { done <- r.Enable(t.Context(), old) }()
	settingsScenarioWait(t, started)
	if err := r.Reset(); err != nil {
		t.Fatal(err)
	}
	close(release)
	if err := settingsScenarioWait(t, done); err == nil {
		t.Fatal("late probe activated restored binding")
	}
	restoreScenarioNoOldPair(t, r, old)
	v := restoreScenarioLoad(t, r, restoreScenarioMetadata(1))
	if v == old || r.EnabledFor(v) {
		t.Fatal("restore inherited obsolete probe")
	}
}

func TestDeliveryRestoreScenarioResetRevokesBeforeWaitingForSuspend(t *testing.T) {
	q := &restoreScenarioQueue{}
	r := restoreScenarioNew(t, q, func(context.Context, DeliverySettingsPair) error { return nil })
	old := restoreScenarioActive(t, r)
	entered, release := make(chan struct{}), make(chan struct{})
	q.set(func(int) error { close(entered); <-release; return nil })
	done := make(chan error, 1)
	go func() { done <- r.Reset() }()
	settingsScenarioWait(t, entered)
	if r.EnabledFor(old) {
		t.Fatal("settings still active while suspension waits")
	}
	if _, err := r.Pair(old); err == nil {
		t.Fatal("old pair still readable during suspension")
	}
	close(release)
	if err := settingsScenarioWait(t, done); err != nil {
		t.Fatal(err)
	}
}

func TestDeliveryRestoreScenarioConstructorFailureAndFormatting(t *testing.T) {
	for _, tc := range []struct {
		name string
		q    DeliveryQueueSuspender
	}{
		{"nil", nil}, {"typed nil", (*restoreScenarioQueue)(nil)},
		{"failure", &restoreScenarioQueue{hook: func(int) error { return errors.New("synthetic-sensitive-constructor") }}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r, err := NewDeliveryRestoreBoundary(settingsScenarioAuthorizer(settingsScenarioAllow), settingsScenarioProber(func(context.Context, DeliverySettingsPair) error { return nil }), tc.q)
			if err == nil || r != nil {
				t.Fatal("unavailable suspension constructed boundary")
			}
			if strings.Contains(fmt.Sprint(err), "synthetic-sensitive") {
				t.Fatal("construction leaked error")
			}
		})
	}
	q := &restoreScenarioQueue{}
	r := restoreScenarioNew(t, q, func(context.Context, DeliverySettingsPair) error { return nil })
	m := restoreScenarioMetadata(1)
	restoreScenarioLoad(t, r, m)
	for _, format := range []string{"%v", "%+v", "%#v"} {
		out := fmt.Sprintf(format, r)
		if strings.Contains(out, "7001") || strings.Contains(out, m.TokenRef.ID) {
			t.Fatal("debug formatting leaked metadata")
		}
	}
}

func TestDeliveryRestoreScenarioWaitingResetFencesAllLoads(t *testing.T) {
	q := &restoreScenarioQueue{}
	r := restoreScenarioNew(t, q, func(context.Context, DeliverySettingsPair) error { return nil })
	old := restoreScenarioActive(t, r)
	entered, release := make(chan struct{}), make(chan struct{})
	q.set(func(int) error { close(entered); <-release; return nil })
	reset := make(chan error, 1)
	go func() { reset <- r.Reset() }()
	settingsScenarioWait(t, entered)
	var called bool
	if _, err := r.Load(t.Context(), func(context.Context) (DeliveryRestoreMetadata, error) {
		called = true
		return restoreScenarioMetadata(2), nil
	}); !errors.Is(err, ErrActivationBusy) || called {
		t.Fatal("load ran while reset suspension unresolved")
	}
	if err := r.Enable(t.Context(), old); !errors.Is(err, ErrActivationBusy) {
		t.Fatal("enable was not fenced by suspension")
	}
	close(release)
	if err := settingsScenarioWait(t, reset); err != nil {
		t.Fatal(err)
	}
	q.set(nil)
	v := restoreScenarioLoad(t, r, restoreScenarioMetadata(2))
	if v == old || r.EnabledFor(v) {
		t.Fatal("post-reset binding was not fresh and disabled")
	}
}

func TestDeliveryRestoreScenarioAlreadyCanceledOrNilContextRevokesBeforeRead(t *testing.T) {
	for _, nilContext := range []bool{false, true} {
		t.Run(fmt.Sprintf("nil=%t", nilContext), func(t *testing.T) {
			q := &restoreScenarioQueue{}
			r := restoreScenarioNew(t, q, func(context.Context, DeliverySettingsPair) error { return nil })
			old := restoreScenarioActive(t, r)
			ctx, cancel := context.WithCancel(t.Context())
			cancel()
			if nilContext {
				ctx = nil
			}
			called := false
			v, err := r.Load(ctx, func(context.Context) (DeliveryRestoreMetadata, error) {
				called = true
				return restoreScenarioMetadata(2), nil
			})
			if err == nil || called || v != (DeliveryPairVersion{}) {
				t.Fatal("invalid context reached loader")
			}
			if q.count() != 3 {
				t.Fatal("canceled load did not suspend queue")
			}
			restoreScenarioNoOldPair(t, r, old)
		})
	}
}

func TestDeliveryRestoreScenarioEveryConcurrentSuspensionMustFinish(t *testing.T) {
	q := &restoreScenarioQueue{}
	r := restoreScenarioNew(t, q, func(context.Context, DeliverySettingsPair) error { return nil })
	old := restoreScenarioActive(t, r)
	entered := make(chan int, 2)
	releases := []chan struct{}{make(chan struct{}), make(chan struct{})}
	var count atomic.Int64
	q.set(func(int) error { n := int(count.Add(1)) - 1; entered <- n; <-releases[n]; return nil })
	done := make(chan error, 2)
	go func() { done <- r.Reset() }()
	go func() { done <- r.Reset() }()
	first := settingsScenarioWait(t, entered)
	second := settingsScenarioWait(t, entered)
	close(releases[first])
	if err := settingsScenarioWait(t, done); err != nil {
		t.Fatal(err)
	}
	called := false
	if _, err := r.Load(t.Context(), func(context.Context) (DeliveryRestoreMetadata, error) {
		called = true
		return restoreScenarioMetadata(2), nil
	}); !errors.Is(err, ErrActivationBusy) || called {
		t.Fatal("one completed reset dropped another suspension barrier")
	}
	if r.EnabledFor(old) {
		t.Fatal("overlapping reset restored permission")
	}
	close(releases[second])
	if err := settingsScenarioWait(t, done); err != nil {
		t.Fatal(err)
	}
	q.set(nil)
	v := restoreScenarioLoad(t, r, restoreScenarioMetadata(2))
	if r.EnabledFor(v) {
		t.Fatal("overlapping reset caused implicit activation")
	}
}
