package backup

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

// Entire suite is mocked. Neither callback resolves a credential, opens a
// socket, constructs a sender, or has access to a queue or backup archive.
type activationTestAuth func(context.Context, DeliveryPairVersion) error

func (f activationTestAuth) AuthorizeDeliveryActivation(ctx context.Context, v DeliveryPairVersion) error {
	return f(ctx, v)
}

type activationTestProbe func(context.Context, DeliveryPairVersion) (DeliveryPairVersion, error)

func (f activationTestProbe) ProbeDeliveryPair(ctx context.Context, v DeliveryPairVersion) (DeliveryPairVersion, error) {
	return f(ctx, v)
}
func activationTestVersion(n byte) DeliveryPairVersion               { return DeliveryPairVersion{n} }
func activationTestAllow(context.Context, DeliveryPairVersion) error { return nil }
func activationTestEcho(_ context.Context, v DeliveryPairVersion) (DeliveryPairVersion, error) {
	return v, nil
}

func activationTestNew(t *testing.T, auth activationTestAuth, prober activationTestProbe) *DeliveryActivation {
	t.Helper()
	a, err := NewDeliveryActivation(auth, prober)
	if err != nil || a == nil {
		t.Fatalf("new activation: %v", err)
	}
	return a
}
func activationTestConfigure(t *testing.T, a *DeliveryActivation, v DeliveryPairVersion) {
	t.Helper()
	if err := a.Configure(v); err != nil {
		t.Fatalf("configure: %v", err)
	}
}
func activationTestEnabled(t *testing.T, a *DeliveryActivation, v DeliveryPairVersion, want bool) {
	t.Helper()
	if a.EnabledFor(v) != want {
		t.Fatalf("EnabledFor got %v want %v", !want, want)
	}
}
func activationTestErr(t *testing.T, got, want error) {
	t.Helper()
	if !errors.Is(got, want) {
		t.Fatalf("unexpected outcome: got %v want %v", got, want)
	}
}

func TestDeliveryActivationDefaultsOffAndRecreatedGateHasNoPreviousApproval(t *testing.T) {
	pair := activationTestVersion(1)
	var auth, probes int
	authorize := activationTestAuth(func(context.Context, DeliveryPairVersion) error { auth++; return nil })
	probe := activationTestProbe(func(ctx context.Context, v DeliveryPairVersion) (DeliveryPairVersion, error) {
		probes++
		return activationTestEcho(ctx, v)
	})
	gate := activationTestNew(t, authorize, probe)
	activationTestEnabled(t, gate, pair, false)
	activationTestEnabled(t, gate, DeliveryPairVersion{}, false)
	activationTestConfigure(t, gate, pair)
	activationTestEnabled(t, gate, pair, false)
	if auth != 0 || probes != 0 {
		t.Fatal("construct/configure initiated effects")
	}
	if err := gate.Enable(t.Context(), pair); err != nil {
		t.Fatal(err)
	}
	activationTestEnabled(t, gate, pair, true)
	reopened := activationTestNew(t, authorize, probe)
	activationTestEnabled(t, reopened, pair, false)
	activationTestConfigure(t, reopened, pair)
	activationTestEnabled(t, reopened, pair, false)
	if auth != 2 || probes != 1 {
		t.Fatalf("unexpected callbacks after reopen: auth=%d probes=%d", auth, probes)
	}
}

func TestDeliveryActivationDeniedPrincipalsCannotProbe(t *testing.T) {
	type principal struct{ admin, confirmed bool }
	type principalKey struct{}
	for _, tc := range []struct {
		name    string
		subject principal
	}{
		{"not administrator", principal{false, true}},
		{"unconfirmed administrator", principal{true, false}},
		{"neither", principal{}},
		{"confirmed administrator", principal{true, true}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			pair := activationTestVersion(1)
			var calls []string
			auth := activationTestAuth(func(ctx context.Context, v DeliveryPairVersion) error {
				calls = append(calls, "auth")
				if v != pair {
					t.Fatal("authorization not bound to configured pair")
				}
				p, ok := ctx.Value(principalKey{}).(principal)
				if !ok || !p.admin || !p.confirmed {
					return errors.New("trusted authorizer denied")
				}
				return nil
			})
			probe := activationTestProbe(func(_ context.Context, v DeliveryPairVersion) (DeliveryPairVersion, error) {
				calls = append(calls, "probe")
				if v != pair {
					t.Fatal("probe changed pair")
				}
				return v, nil
			})
			gate := activationTestNew(t, auth, probe)
			activationTestConfigure(t, gate, pair)
			ctx := context.WithValue(t.Context(), principalKey{}, tc.subject)
			err := gate.Enable(ctx, pair)
			want := tc.subject.admin && tc.subject.confirmed
			if want {
				if err != nil {
					t.Fatal(err)
				}
				if strings.Join(calls, ",") != "auth,probe,auth" {
					t.Fatalf("trusted auth/probe order: %v", calls)
				}
			} else {
				activationTestErr(t, err, ErrActivationDenied)
				if strings.Join(calls, ",") != "auth" {
					t.Fatalf("denied request executed extra effects: %v", calls)
				}
			}
			activationTestEnabled(t, gate, pair, want)
		})
	}
}

func TestDeliveryActivationRequiresExactVersionAtEnableAndProbeReceipt(t *testing.T) {
	want, other := activationTestVersion(1), activationTestVersion(2)
	for _, got := range []DeliveryPairVersion{{}, other, want} {
		t.Run(fmt.Sprintf("%x", got[0]), func(t *testing.T) {
			var authCalls, probeCalls int
			gate := activationTestNew(t, func(_ context.Context, v DeliveryPairVersion) error {
				authCalls++
				if v != want {
					t.Fatal("authorized other pair")
				}
				return nil
			}, func(_ context.Context, v DeliveryPairVersion) (DeliveryPairVersion, error) {
				probeCalls++
				if v != want {
					t.Fatal("probed other pair")
				}
				return got, nil
			})
			activationTestConfigure(t, gate, want)
			if err := gate.Enable(t.Context(), other); err == nil {
				t.Fatal("enabled wrong configured version")
			}
			if authCalls != 0 || probeCalls != 0 {
				t.Fatal("wrong configured version produced effects")
			}
			err := gate.Enable(t.Context(), want)
			if got == want {
				if err != nil {
					t.Fatal(err)
				}
				if authCalls != 2 || probeCalls != 1 {
					t.Fatalf("wrong callback counts %d %d", authCalls, probeCalls)
				}
			} else {
				activationTestErr(t, err, ErrActivationProbe)
				if authCalls != 1 || probeCalls != 1 {
					t.Fatalf("unexpected callbacks after nonmatching receipt %d %d", authCalls, probeCalls)
				}
			}
			activationTestEnabled(t, gate, want, got == want)
			activationTestEnabled(t, gate, other, false)
		})
	}
}

func TestDeliveryActivationRevalidatesSameTrustedAuthorizationAfterProbe(t *testing.T) {
	pair := activationTestVersion(3)
	type confirmationKey struct{}
	stamp := new(int)
	var enabledAuth atomic.Bool
	enabledAuth.Store(true)
	var calls int
	auth := activationTestAuth(func(ctx context.Context, v DeliveryPairVersion) error {
		calls++
		if ctx.Value(confirmationKey{}) != stamp || v != pair {
			t.Fatal("callback lost bound authorization context or pair")
		}
		if !enabledAuth.Load() {
			return errors.New("confirmation expired during probe")
		}
		return nil
	})
	probe := activationTestProbe(func(_ context.Context, v DeliveryPairVersion) (DeliveryPairVersion, error) {
		enabledAuth.Store(false)
		return v, nil
	})
	gate := activationTestNew(t, auth, probe)
	activationTestConfigure(t, gate, pair)
	err := gate.Enable(context.WithValue(t.Context(), confirmationKey{}, stamp), pair)
	activationTestErr(t, err, ErrActivationDenied)
	if calls != 2 {
		t.Fatalf("authorization calls %d want 2", calls)
	}
	activationTestEnabled(t, gate, pair, false)
}

func TestDeliveryActivationZeroVersionsAndInvalidCallbacksFailBeforeEffects(t *testing.T) {
	var noAuth activationTestAuth
	var noProbe activationTestProbe
	for _, tc := range []struct {
		name  string
		auth  DeliveryAdminAuthorizer
		probe DeliveryProber
	}{
		{"nil authorizer", nil, activationTestProbe(activationTestEcho)},
		{"nil prober", activationTestAuth(activationTestAllow), nil},
		{"typed nil authorizer", noAuth, activationTestProbe(activationTestEcho)},
		{"typed nil prober", activationTestAuth(activationTestAllow), noProbe},
	} {
		t.Run(tc.name, func(t *testing.T) {
			gate, err := NewDeliveryActivation(tc.auth, tc.probe)
			if gate != nil {
				t.Fatal("invalid callbacks returned gate")
			}
			activationTestErr(t, err, ErrActivationConfiguration)
		})
	}
	var calls int
	gate := activationTestNew(t, func(context.Context, DeliveryPairVersion) error { calls++; return nil }, func(_ context.Context, v DeliveryPairVersion) (DeliveryPairVersion, error) { calls++; return v, nil })
	activationTestErr(t, gate.Configure(DeliveryPairVersion{}), ErrActivationConfiguration)
	if err := gate.Enable(t.Context(), DeliveryPairVersion{}); err == nil {
		t.Fatal("zero version enabled")
	}
	if err := gate.Enable(t.Context(), activationTestVersion(9)); err == nil {
		t.Fatal("unconfigured gate enabled")
	}
	if calls != 0 {
		t.Fatal("invalid version produced effects")
	}
	var zero DeliveryActivation
	if zero.EnabledFor(activationTestVersion(9)) {
		t.Fatal("zero value active")
	}
}

func TestDeliveryActivationNoRawCallbackErrorsInReturnedErrors(t *testing.T) {
	const marker = "SYNTHETIC_PRIVATE_TOKEN_URL_AND_CHAT"
	underlying := errors.New(marker)
	for _, phase := range []string{"first authorization", "probe", "revalidation"} {
		t.Run(phase, func(t *testing.T) {
			pair := activationTestVersion(7)
			var authCount int
			gate := activationTestNew(t, func(context.Context, DeliveryPairVersion) error {
				authCount++
				if phase == "first authorization" || phase == "revalidation" && authCount == 2 {
					return fmt.Errorf("credential source %s: %w", marker, underlying)
				}
				return nil
			}, func(_ context.Context, v DeliveryPairVersion) (DeliveryPairVersion, error) {
				if phase == "probe" {
					return v, fmt.Errorf("private request %s: %w", marker, underlying)
				}
				return v, nil
			})
			activationTestConfigure(t, gate, pair)
			err := gate.Enable(t.Context(), pair)
			want := ErrActivationDenied
			if phase == "probe" {
				want = ErrActivationProbe
			}
			activationTestErr(t, err, want)
			if errors.Is(err, underlying) || errors.Unwrap(err) != nil || strings.Contains(fmt.Sprintf("%v %+v %#v", err, err, err), marker) {
				t.Fatal("returned error leaked raw diagnostic")
			}
			activationTestEnabled(t, gate, pair, false)
		})
	}
}

func activationTestWait(t *testing.T, ch <-chan struct{}, what string) {
	t.Helper()
	select {
	case <-ch:
	case <-time.After(4 * time.Second):
		t.Fatalf("timeout waiting for %s", what)
	}
}
func activationTestResult(t *testing.T, ch <-chan error, what string) error {
	t.Helper()
	select {
	case err := <-ch:
		return err
	case <-time.After(4 * time.Second):
		t.Fatalf("timeout waiting for %s", what)
		return nil
	}
}

func TestDeliveryActivationInFlightProbeCannotCommitAfterInvalidation(t *testing.T) {
	old, next := activationTestVersion(1), activationTestVersion(2)
	cases := []struct {
		name       string
		invalidate func(*DeliveryActivation) error
		ready      DeliveryPairVersion
	}{
		{"rotate", func(a *DeliveryActivation) error { return a.Configure(next) }, next},
		{"configure even same marker", func(a *DeliveryActivation) error { return a.Configure(old) }, old},
		{"disable", func(a *DeliveryActivation) error { a.Disable(); return nil }, old},
		{"restore reset", func(a *DeliveryActivation) error { a.Reset(); return nil }, DeliveryPairVersion{}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			entered, release := make(chan struct{}), make(chan struct{})
			var releaseOnce sync.Once
			unblock := func() { releaseOnce.Do(func() { close(release) }) }
			defer unblock()
			var probes atomic.Int32
			gate := activationTestNew(t, activationTestAllow, func(_ context.Context, v DeliveryPairVersion) (DeliveryPairVersion, error) {
				if probes.Add(1) == 1 {
					close(entered)
					<-release
				}
				return v, nil // deliberately ignore cancellation: version CAS is required
			})
			activationTestConfigure(t, gate, old)
			completed := make(chan error, 1)
			go func() { completed <- gate.Enable(t.Context(), old) }()
			activationTestWait(t, entered, "probe to enter")
			invalidation := make(chan error, 1)
			go func() { invalidation <- tc.invalidate(gate) }()
			if err := activationTestResult(t, invalidation, "invalidation while probe blocked"); err != nil {
				t.Fatal(err)
			}
			activationTestEnabled(t, gate, old, false)
			activationTestEnabled(t, gate, next, false)
			unblock()
			activationTestErr(t, activationTestResult(t, completed, "stale probe"), ErrActivationStale)
			activationTestEnabled(t, gate, old, false)
			activationTestEnabled(t, gate, next, false)
			if tc.ready == (DeliveryPairVersion{}) {
				if err := gate.Enable(t.Context(), old); err == nil {
					t.Fatal("restore implicitly kept configured generation")
				}
				if probes.Load() != 1 {
					t.Fatal("restore revived old probe")
				}
				activationTestConfigure(t, gate, next)
				tc.ready = next
			}
			if err := gate.Enable(t.Context(), tc.ready); err != nil {
				t.Fatal(err)
			}
			activationTestEnabled(t, gate, tc.ready, true)
			if probes.Load() != 2 {
				t.Fatal("fresh authorization did not use fresh probe")
			}
		})
	}
}

func TestDeliveryActivationConcurrentEnableDoesNotStartSecondProbe(t *testing.T) {
	pair := activationTestVersion(4)
	entered, release := make(chan struct{}), make(chan struct{})
	var once sync.Once
	unblock := func() { once.Do(func() { close(release) }) }
	defer unblock()
	var calls atomic.Int32
	gate := activationTestNew(t, activationTestAllow, func(_ context.Context, v DeliveryPairVersion) (DeliveryPairVersion, error) {
		if calls.Add(1) == 1 {
			close(entered)
			<-release
		}
		return v, nil
	})
	activationTestConfigure(t, gate, pair)
	first, second := make(chan error, 1), make(chan error, 1)
	go func() { first <- gate.Enable(t.Context(), pair) }()
	activationTestWait(t, entered, "first probe")
	go func() { second <- gate.Enable(t.Context(), pair) }()
	activationTestErr(t, activationTestResult(t, second, "rejection of concurrent enable"), ErrActivationBusy)
	if calls.Load() != 1 {
		t.Fatal("duplicate concurrent probe")
	}
	activationTestEnabled(t, gate, pair, false)
	unblock()
	if err := activationTestResult(t, first, "first enable"); err != nil {
		t.Fatal(err)
	}
	activationTestEnabled(t, gate, pair, true)
}

func TestDeliveryActivationCancellationBeforeEffectsAndWhileProbeBlocked(t *testing.T) {
	for _, phase := range []string{"already canceled", "expired deadline", "cancel during probe"} {
		t.Run(phase, func(t *testing.T) {
			pair := activationTestVersion(5)
			entered, release := make(chan struct{}), make(chan struct{})
			var once sync.Once
			unblock := func() { once.Do(func() { close(release) }) }
			defer unblock()
			var auth, probes atomic.Int32
			gate := activationTestNew(t, func(context.Context, DeliveryPairVersion) error { auth.Add(1); return nil }, func(_ context.Context, v DeliveryPairVersion) (DeliveryPairVersion, error) {
				probes.Add(1)
				close(entered)
				<-release
				return v, nil
			})
			activationTestConfigure(t, gate, pair)
			var ctx context.Context
			var cancel context.CancelFunc
			if phase == "expired deadline" {
				ctx, cancel = context.WithDeadline(t.Context(), time.Now().Add(-time.Second))
			} else {
				ctx, cancel = context.WithCancel(t.Context())
			}
			defer cancel()
			done := make(chan error, 1)
			if phase != "cancel during probe" {
				cancel()
			}
			go func() { done <- gate.Enable(ctx, pair) }()
			if phase == "cancel during probe" {
				activationTestWait(t, entered, "probe to enter")
				cancel()
				unblock()
			}
			activationTestErr(t, activationTestResult(t, done, phase), ErrActivationCanceled)
			activationTestEnabled(t, gate, pair, false)
			want := int32(0)
			if phase == "cancel during probe" {
				want = 1
			}
			if auth.Load() != want || probes.Load() != want {
				t.Fatalf("cancellation emitted side effects auth/probe %d/%d want %d/%d", auth.Load(), probes.Load(), want, want)
			}
		})
	}
}

func TestDeliveryActivationCancelDuringRevalidationCannotCommit(t *testing.T) {
	pair := activationTestVersion(6)
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	n := 0
	gate := activationTestNew(t, func(context.Context, DeliveryPairVersion) error {
		n++
		if n == 2 {
			cancel()
		}
		return nil
	}, activationTestEcho)
	activationTestConfigure(t, gate, pair)
	activationTestErr(t, gate.Enable(ctx, pair), ErrActivationCanceled)
	activationTestEnabled(t, gate, pair, false)
}

func TestDeliveryActivationRotateAfterSuccessDoesNotReuseOldApproval(t *testing.T) {
	old, next := activationTestVersion(8), activationTestVersion(9)
	var seen []DeliveryPairVersion
	gate := activationTestNew(t, activationTestAllow, func(_ context.Context, v DeliveryPairVersion) (DeliveryPairVersion, error) {
		seen = append(seen, v)
		return v, nil
	})
	activationTestConfigure(t, gate, old)
	if err := gate.Enable(t.Context(), old); err != nil {
		t.Fatal(err)
	}
	activationTestEnabled(t, gate, old, true)
	activationTestConfigure(t, gate, next)
	activationTestEnabled(t, gate, old, false)
	activationTestEnabled(t, gate, next, false)
	if len(seen) != 1 {
		t.Fatal("rotation implicitly probed new pair")
	}
	if err := gate.Enable(t.Context(), old); err == nil {
		t.Fatal("rotation retained old pair")
	}
	if err := gate.Enable(t.Context(), next); err != nil {
		t.Fatal(err)
	}
	activationTestEnabled(t, gate, old, false)
	activationTestEnabled(t, gate, next, true)
	if len(seen) != 2 || seen[0] != old || seen[1] != next {
		t.Fatal("rotation did not require exact new pair probe")
	}
}

func TestDeliveryActivationDisableAndRestoreNeverAutomaticallyRevive(t *testing.T) {
	pair := activationTestVersion(11)
	var probes int
	gate := activationTestNew(t, activationTestAllow, func(_ context.Context, v DeliveryPairVersion) (DeliveryPairVersion, error) { probes++; return v, nil })
	activationTestConfigure(t, gate, pair)
	if err := gate.Enable(t.Context(), pair); err != nil {
		t.Fatal(err)
	}
	gate.Disable()
	gate.Disable()
	activationTestEnabled(t, gate, pair, false)
	if probes != 1 {
		t.Fatal("disable caused side effects")
	}
	if err := gate.Enable(t.Context(), pair); err != nil {
		t.Fatal(err)
	}
	gate.Reset()
	gate.Reset()
	activationTestEnabled(t, gate, pair, false)
	if err := gate.Enable(t.Context(), pair); err == nil {
		t.Fatal("restore retained prior configuration")
	}
	activationTestConfigure(t, gate, pair)
	activationTestEnabled(t, gate, pair, false)
	if probes != 2 {
		t.Fatal("restore or reconfigure implicitly sent probe")
	}
}

func TestDeliveryActivationNewVersionCanEnableWhileOldProviderIgnoresCancel(t *testing.T) {
	old, next := activationTestVersion(21), activationTestVersion(22)
	entered, release := make(chan context.Context, 1), make(chan struct{})
	var once sync.Once
	unblock := func() { once.Do(func() { close(release) }) }
	defer unblock()
	var probes atomic.Int32
	gate := activationTestNew(t, activationTestAllow, func(ctx context.Context, v DeliveryPairVersion) (DeliveryPairVersion, error) {
		probes.Add(1)
		if v == old {
			entered <- ctx
			<-release // simulate a provider that observes cancellation but responds late
		}
		return v, nil
	})
	activationTestConfigure(t, gate, old)
	oldDone := make(chan error, 1)
	go func() { oldDone <- gate.Enable(t.Context(), old) }()
	var previous context.Context
	select {
	case previous = <-entered:
	case <-time.After(4 * time.Second):
		t.Fatal("old probe did not start")
	}
	activationTestConfigure(t, gate, next)
	activationTestWait(t, previous.Done(), "old probe context to stop")
	freshDone := make(chan error, 1)
	go func() { freshDone <- gate.Enable(t.Context(), next) }()
	if err := activationTestResult(t, freshDone, "fresh enable while old probe blocked"); err != nil {
		t.Fatal(err)
	}
	activationTestEnabled(t, gate, next, true)
	unblock()
	activationTestErr(t, activationTestResult(t, oldDone, "old completion"), ErrActivationStale)
	activationTestEnabled(t, gate, old, false)
	activationTestEnabled(t, gate, next, true)
	if probes.Load() != 2 {
		t.Fatal("incorrect probe count across rotations")
	}
}

func TestDeliveryActivationInvalidatedWhileAuthorizingCannotStartProbe(t *testing.T) {
	pair := activationTestVersion(20)
	entered, release := make(chan struct{}), make(chan struct{})
	var once sync.Once
	unblock := func() { once.Do(func() { close(release) }) }
	defer unblock()
	var probes atomic.Int32
	gate := activationTestNew(t, func(context.Context, DeliveryPairVersion) error {
		close(entered)
		<-release
		return nil
	}, func(_ context.Context, v DeliveryPairVersion) (DeliveryPairVersion, error) {
		probes.Add(1)
		return v, nil
	})
	activationTestConfigure(t, gate, pair)
	done := make(chan error, 1)
	go func() { done <- gate.Enable(t.Context(), pair) }()
	activationTestWait(t, entered, "authorization")
	reset := make(chan struct{})
	go func() { gate.Reset(); close(reset) }()
	activationTestWait(t, reset, "reset while authorization blocked")
	unblock()
	activationTestErr(t, activationTestResult(t, done, "invalidated authorization"), ErrActivationStale)
	if probes.Load() != 0 {
		t.Fatal("invalidated authorization still probed old pair")
	}
	activationTestEnabled(t, gate, pair, false)
}
