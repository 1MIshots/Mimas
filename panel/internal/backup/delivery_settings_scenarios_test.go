package backup

import (
	"context"
	"errors"
	"fmt"
	"reflect"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	mimcrypto "github.com/1mishots/mimas/panel/internal/crypto"
)

// These independent contract scenarios use only immutable public credential
// references and fake probes. They never obtain a token or open a connection.
type settingsScenarioAuthorizer func(context.Context, DeliveryPairVersion) error

func (f settingsScenarioAuthorizer) AuthorizeDeliveryActivation(ctx context.Context, v DeliveryPairVersion) error {
	return f(ctx, v)
}

type settingsScenarioProber func(context.Context, DeliverySettingsPair) error

func (f settingsScenarioProber) ProbeDeliverySettings(ctx context.Context, p DeliverySettingsPair) error {
	return f(ctx, p)
}
func settingsScenarioAllow(context.Context, DeliveryPairVersion) error { return nil }
func settingsScenarioRef(revision int64) mimcrypto.TelegramTokenRef {
	return mimcrypto.TelegramTokenRef{ID: "00000000-0000-4000-8000-000000000001", Revision: revision}
}
func settingsScenarioNew(t *testing.T, a settingsScenarioAuthorizer, p settingsScenarioProber) *DeliverySettings {
	t.Helper()
	s, err := NewDeliverySettings(a, p)
	if err != nil {
		t.Fatal(err)
	}
	return s
}
func settingsScenarioConfigure(t *testing.T, s *DeliverySettings, chat int64, ref mimcrypto.TelegramTokenRef) DeliveryPairVersion {
	t.Helper()
	v, err := s.Configure(t.Context(), chat, ref)
	if err != nil {
		t.Fatal(err)
	}
	if v == (DeliveryPairVersion{}) {
		t.Fatal("zero pair version")
	}
	return v
}
func settingsScenarioWait[T any](t *testing.T, ch <-chan T) T {
	t.Helper()
	select {
	case got := <-ch:
		return got
	case <-time.After(5 * time.Second):
		t.Fatal("scenario synchronization timed out")
		var zero T
		return zero
	}
}
func settingsScenarioPair(t *testing.T, s *DeliverySettings, v DeliveryPairVersion, chat int64, ref mimcrypto.TelegramTokenRef) {
	t.Helper()
	p, err := s.Pair(v)
	if err != nil {
		t.Fatal(err)
	}
	if p.Version != v || p.ChatID != chat || p.TokenRef != ref {
		t.Fatal("pair was mixed or relabelled")
	}
}

func TestDeliverySettingsScenarioExactPairAndNoAmbientActivation(t *testing.T) {
	var probes []DeliverySettingsPair
	s := settingsScenarioNew(t, settingsScenarioAllow, func(_ context.Context, p DeliverySettingsPair) error { probes = append(probes, p); return nil })
	ref := settingsScenarioRef(1)
	first := settingsScenarioConfigure(t, s, 7001, ref)
	if s.EnabledFor(first) || len(probes) != 0 {
		t.Fatal("configure activated or probed")
	}
	settingsScenarioPair(t, s, first, 7001, ref)
	if err := s.Enable(t.Context(), first); err != nil {
		t.Fatal(err)
	}
	if !s.EnabledFor(first) || len(probes) != 1 {
		t.Fatal("explicit activation not bound")
	}
	if probes[0].Version != first || probes[0].ChatID != 7001 || probes[0].TokenRef != ref {
		t.Fatal("probe did not receive exact immutable pair")
	}
	// Token revision, token identity, chat-only change, and return to the
	// original values each require a different marker and a new activation.
	pairs := []struct {
		chat int64
		ref  mimcrypto.TelegramTokenRef
	}{
		{7001, settingsScenarioRef(2)},
		{7001, mimcrypto.TelegramTokenRef{ID: "00000000-0000-4000-8000-000000000002", Revision: 2}},
		{7002, mimcrypto.TelegramTokenRef{ID: "00000000-0000-4000-8000-000000000002", Revision: 2}},
		{7001, ref},
	}
	seen := map[DeliveryPairVersion]bool{first: true}
	old := first
	for _, p := range pairs {
		v := settingsScenarioConfigure(t, s, p.chat, p.ref)
		if seen[v] {
			t.Fatal("version reused across pair changes")
		}
		seen[v] = true
		if s.EnabledFor(old) || s.EnabledFor(v) {
			t.Fatal("configuration inherited approval")
		}
		if _, err := s.Pair(old); err == nil {
			t.Fatal("old revision resolved to new pair")
		}
		before := len(probes)
		if err := s.Enable(t.Context(), old); err == nil {
			t.Fatal("stale marker activated")
		}
		if len(probes) != before {
			t.Fatal("stale activation reached prober")
		}
		settingsScenarioPair(t, s, v, p.chat, p.ref)
		if err := s.Enable(t.Context(), v); err != nil {
			t.Fatal(err)
		}
		if !s.EnabledFor(v) {
			t.Fatal("fresh pair failed activation")
		}
		old = v
	}
}

func TestDeliverySettingsScenarioBlockedProbeCannotSurvivePairChange(t *testing.T) {
	for _, op := range []string{"chat", "token revision", "token ID", "disable", "reset"} {
		t.Run(op, func(t *testing.T) {
			entered := make(chan DeliverySettingsPair, 1)
			release := make(chan struct{})
			defer close(release)
			s := settingsScenarioNew(t, settingsScenarioAllow, func(_ context.Context, p DeliverySettingsPair) error { entered <- p; <-release; return nil })
			first := settingsScenarioConfigure(t, s, 7001, settingsScenarioRef(1))
			done := make(chan error, 1)
			go func() { done <- s.Enable(t.Context(), first) }()
			got := settingsScenarioWait(t, entered)
			if got.Version != first || got.ChatID != 7001 || got.TokenRef != settingsScenarioRef(1) {
				t.Fatal("wrong starting pair")
			}
			var next DeliveryPairVersion
			switch op {
			case "chat":
				next = settingsScenarioConfigure(t, s, 7002, settingsScenarioRef(1))
			case "token revision":
				next = settingsScenarioConfigure(t, s, 7001, settingsScenarioRef(2))
			case "token ID":
				ref := settingsScenarioRef(1)
				ref.ID = "00000000-0000-4000-8000-000000000002"
				next = settingsScenarioConfigure(t, s, 7001, ref)
			case "disable":
				s.Disable()
			case "reset":
				s.Reset()
			}
			// The provider deliberately ignores cancellation and returns success.
			release <- struct{}{}
			if err := settingsScenarioWait(t, done); err == nil {
				t.Fatal("stale successful probe activated")
			}
			if s.EnabledFor(first) || s.EnabledFor(next) {
				t.Fatal("late probe granted activation")
			}
		})
	}
}

func TestDeliverySettingsScenarioChangeTokenRevokesBeforeMutationAndCommitsExactRef(t *testing.T) {
	s := settingsScenarioNew(t, settingsScenarioAllow, func(context.Context, DeliverySettingsPair) error { return nil })
	first := settingsScenarioConfigure(t, s, 7001, settingsScenarioRef(1))
	if err := s.Enable(t.Context(), first); err != nil {
		t.Fatal(err)
	}
	var calls int
	next, err := s.ChangeToken(t.Context(), first, 7002, func(_ context.Context, old mimcrypto.TelegramTokenRef) (mimcrypto.TelegramTokenRef, error) {
		calls++
		if old != settingsScenarioRef(1) {
			t.Fatal("mutation received another credential")
		}
		if s.EnabledFor(first) {
			t.Fatal("old grant still live inside credential mutation")
		}
		if _, err := s.Pair(first); err == nil {
			t.Fatal("old reference still resolvable during mutation")
		}
		return settingsScenarioRef(2), nil
	})
	if err != nil || calls != 1 || next == first || next == (DeliveryPairVersion{}) {
		t.Fatalf("mutation failed: calls=%d error=%v", calls, err)
	}
	settingsScenarioPair(t, s, next, 7002, settingsScenarioRef(2))
	if s.EnabledFor(next) {
		t.Fatal("mutation auto-activated replacement")
	}
	if err := s.Enable(t.Context(), next); err != nil {
		t.Fatal(err)
	}
	if !s.EnabledFor(next) {
		t.Fatal("fresh replacement could not activate")
	}
}

func TestDeliverySettingsScenarioLateTokenMutationCannotUndoInvalidation(t *testing.T) {
	for _, op := range []string{"disable", "reset", "configure"} {
		t.Run(op, func(t *testing.T) {
			var vault atomic.Value
			vault.Store(settingsScenarioRef(1))
			var probes atomic.Int64
			s := settingsScenarioNew(t, settingsScenarioAllow, func(_ context.Context, p DeliverySettingsPair) error {
				probes.Add(1)
				if p.TokenRef != vault.Load().(mimcrypto.TelegramTokenRef) {
					return errors.New("stale synthetic reference")
				}
				return nil
			})
			first := settingsScenarioConfigure(t, s, 7001, settingsScenarioRef(1))
			if err := s.Enable(t.Context(), first); err != nil {
				t.Fatal(err)
			}
			entered := make(chan struct{}, 1)
			release := make(chan struct{})
			defer close(release)
			done := make(chan error, 1)
			go func() {
				_, err := s.ChangeToken(t.Context(), first, 7002, func(context.Context, mimcrypto.TelegramTokenRef) (mimcrypto.TelegramTokenRef, error) {
					entered <- struct{}{}
					<-release
					vault.Store(settingsScenarioRef(2))
					return settingsScenarioRef(2), nil
				})
				done <- err
			}()
			settingsScenarioWait(t, entered)
			switch op {
			case "disable":
				s.Disable()
			case "reset":
				s.Reset()
			case "configure":
				if _, err := s.Configure(t.Context(), 7003, settingsScenarioRef(1)); !errors.Is(err, ErrActivationBusy) {
					t.Fatalf("unresolved write allowed metadata load: %v", err)
				}
			}
			// Neither reset/disable nor another invalidation may erase the fence while
			// the fake vault writer ignores cancellation. No stale ref can be rebound.
			for i := 0; i < 2; i++ {
				if _, err := s.Configure(t.Context(), 7001, settingsScenarioRef(1)); !errors.Is(err, ErrActivationBusy) {
					t.Fatalf("write fence lost: %v", err)
				}
				s.Disable()
				s.Reset()
			}
			if _, err := s.ChangeToken(t.Context(), DeliveryPairVersion{}, 7001, func(context.Context, mimcrypto.TelegramTokenRef) (mimcrypto.TelegramTokenRef, error) {
				t.Error("overlapping writer called")
				return settingsScenarioRef(3), nil
			}); !errors.Is(err, ErrActivationBusy) {
				t.Fatalf("overlapping writer did not fail busy: %v", err)
			}
			if err := s.Enable(t.Context(), first); err == nil {
				t.Fatal("stale reference enabled while vault write unresolved")
			}
			if probes.Load() != 1 {
				t.Fatal("unresolved writer permitted another probe")
			}
			release <- struct{}{}
			if err := settingsScenarioWait(t, done); err == nil {
				t.Fatal("late write result published after invalidation")
			}
			if s.EnabledFor(first) {
				t.Fatal("late write restored approval")
			}
			if _, err := s.Pair(first); err == nil {
				t.Fatal("late write restored old metadata")
			}
			// Reconciliation is explicit and takes the committed new ref, not the
			// callback's stale request. It still needs a new authorized probe.
			current := settingsScenarioConfigure(t, s, 7002, vault.Load().(mimcrypto.TelegramTokenRef))
			if s.EnabledFor(current) || probes.Load() != 1 {
				t.Fatal("reconciliation auto-enabled or probed")
			}
			settingsScenarioPair(t, s, current, 7002, settingsScenarioRef(2))
			if err := s.Enable(t.Context(), current); err != nil {
				t.Fatal(err)
			}
			if !s.EnabledFor(current) || probes.Load() != 2 {
				t.Fatal("fresh reconciled pair did not require explicit probe")
			}
		})
	}
}

func TestDeliverySettingsScenarioFailureNeverRestoresOldGrantOrLeaksProviderError(t *testing.T) {
	const marker = "synthetic settings provider private detail"
	for _, failure := range []string{"error", "invalid reference"} {
		t.Run(failure, func(t *testing.T) {
			s := settingsScenarioNew(t, settingsScenarioAllow, func(context.Context, DeliverySettingsPair) error { return nil })
			first := settingsScenarioConfigure(t, s, 7001, settingsScenarioRef(1))
			if err := s.Enable(t.Context(), first); err != nil {
				t.Fatal(err)
			}
			_, err := s.ChangeToken(t.Context(), first, 7001, func(context.Context, mimcrypto.TelegramTokenRef) (mimcrypto.TelegramTokenRef, error) {
				if failure == "error" {
					return mimcrypto.TelegramTokenRef{}, errors.New(marker)
				}
				return mimcrypto.TelegramTokenRef{}, nil
			})
			if err == nil || strings.Contains(err.Error(), marker) {
				t.Fatalf("unsafe error: %v", err)
			}
			if s.EnabledFor(first) {
				t.Fatal("failed mutation restored old grant")
			}
			if _, err := s.Pair(first); err == nil {
				t.Fatal("failed mutation left old pair usable")
			}
			text := fmt.Sprintf("%v %+v %#v", s, s, s)
			if strings.Contains(text, marker) {
				t.Fatal("settings formatter leaked provider detail")
			}
		})
	}
}

func TestDeliverySettingsScenarioConcurrentRotationWinsOnlyOnce(t *testing.T) {
	s := settingsScenarioNew(t, settingsScenarioAllow, func(context.Context, DeliverySettingsPair) error { return nil })
	first := settingsScenarioConfigure(t, s, 7001, settingsScenarioRef(1))
	entered := make(chan struct{}, 1)
	release := make(chan struct{})
	defer close(release)
	done := make(chan error, 1)
	var mutations atomic.Int64
	mutate := func(context.Context, mimcrypto.TelegramTokenRef) (mimcrypto.TelegramTokenRef, error) {
		mutations.Add(1)
		entered <- struct{}{}
		<-release
		return settingsScenarioRef(2), nil
	}
	go func() { _, err := s.ChangeToken(t.Context(), first, 7001, mutate); done <- err }()
	settingsScenarioWait(t, entered)
	_, err := s.ChangeToken(t.Context(), first, 7002, func(context.Context, mimcrypto.TelegramTokenRef) (mimcrypto.TelegramTokenRef, error) {
		mutations.Add(1)
		return settingsScenarioRef(3), nil
	})
	if err == nil || mutations.Load() != 1 {
		t.Fatal("competing mutation crossed compare-and-swap boundary")
	}
	release <- struct{}{}
	if err := settingsScenarioWait(t, done); err != nil {
		t.Fatal(err)
	}
}

func TestDeliverySettingsScenarioProbeRetainsExactSnapshotWhenPairChanges(t *testing.T) {
	var mu sync.Mutex
	var recorded []DeliverySettingsPair
	entered := make(chan struct{}, 1)
	release := make(chan struct{})
	defer close(release)
	s := settingsScenarioNew(t, settingsScenarioAllow, func(_ context.Context, p DeliverySettingsPair) error {
		mu.Lock()
		recorded = append(recorded, p)
		mu.Unlock()
		entered <- struct{}{}
		<-release
		if p.ChatID != 7001 || p.TokenRef != settingsScenarioRef(1) {
			return errors.New("pair mixed after change")
		}
		return nil
	})
	first := settingsScenarioConfigure(t, s, 7001, settingsScenarioRef(1))
	done := make(chan error, 1)
	go func() { done <- s.Enable(t.Context(), first) }()
	settingsScenarioWait(t, entered)
	next := settingsScenarioConfigure(t, s, 7002, settingsScenarioRef(2))
	settingsScenarioPair(t, s, next, 7002, settingsScenarioRef(2))
	release <- struct{}{}
	if err := settingsScenarioWait(t, done); err == nil {
		t.Fatal("old snapshot activated replacement")
	}
	mu.Lock()
	defer mu.Unlock()
	want := []DeliverySettingsPair{{Version: first, ChatID: 7001, TokenRef: settingsScenarioRef(1)}}
	if !reflect.DeepEqual(recorded, want) {
		t.Fatal("immutable snapshot changed after configuration")
	}
}

func TestDeliverySettingsScenarioInvalidInputCannotReachProviders(t *testing.T) {
	cases := []struct {
		name string
		chat int64
		ref  mimcrypto.TelegramTokenRef
	}{
		{"zero chat", 0, settingsScenarioRef(1)}, {"negative chat", -7001, settingsScenarioRef(1)},
		{"empty ref", 7001, mimcrypto.TelegramTokenRef{}},
		{"zero revision", 7001, settingsScenarioRef(0)}, {"negative revision", 7001, settingsScenarioRef(-1)},
		{"malformed ID", 7001, mimcrypto.TelegramTokenRef{ID: "not-a-uuid", Revision: 1}},
		{"wrong UUID version", 7001, mimcrypto.TelegramTokenRef{ID: "00000000-0000-1000-8000-000000000001", Revision: 1}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var calls int
			s := settingsScenarioNew(t, func(context.Context, DeliveryPairVersion) error { calls++; return nil }, func(context.Context, DeliverySettingsPair) error { calls++; return nil })
			if _, err := s.Configure(t.Context(), tc.chat, tc.ref); err == nil {
				t.Fatal("invalid pair accepted")
			}
			if calls != 0 {
				t.Fatal("configuration reached provider")
			}
		})
	}
}

func TestDeliverySettingsScenarioCredentialChangeRequiresConfirmationTwice(t *testing.T) {
	for _, denyCall := range []int{1, 2} {
		t.Run(fmt.Sprintf("denial_%d", denyCall), func(t *testing.T) {
			var checks, mutations int
			s := settingsScenarioNew(t, func(context.Context, DeliveryPairVersion) error {
				checks++
				if checks == denyCall {
					return errors.New("synthetic permission failure")
				}
				return nil
			}, func(context.Context, DeliverySettingsPair) error { return nil })
			first := settingsScenarioConfigure(t, s, 7001, settingsScenarioRef(1))
			_, err := s.ChangeToken(t.Context(), first, 7002, func(context.Context, mimcrypto.TelegramTokenRef) (mimcrypto.TelegramTokenRef, error) {
				mutations++
				return settingsScenarioRef(2), nil
			})
			if !errors.Is(err, ErrActivationDenied) || checks != denyCall {
				t.Fatalf("authorization outcome checks=%d error=%v", checks, err)
			}
			if mutations != denyCall-1 {
				t.Fatalf("credential callback count=%d", mutations)
			}
			if s.EnabledFor(first) {
				t.Fatal("denied mutation enabled delivery")
			}
			if denyCall == 2 {
				if _, err := s.Pair(first); err == nil {
					t.Fatal("lost confirmation restored old pair")
				}
			}
		})
	}
}

func TestDeliverySettingsScenarioCanceledMutationCannotBindReturnedReference(t *testing.T) {
	s := settingsScenarioNew(t, settingsScenarioAllow, func(context.Context, DeliverySettingsPair) error { return nil })
	first := settingsScenarioConfigure(t, s, 7001, settingsScenarioRef(1))
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	var calls int
	_, err := s.ChangeToken(ctx, first, 7002, func(context.Context, mimcrypto.TelegramTokenRef) (mimcrypto.TelegramTokenRef, error) {
		calls++
		cancel()
		return settingsScenarioRef(2), nil
	})
	if !errors.Is(err, ErrActivationCanceled) || calls != 1 {
		t.Fatalf("canceled mutation calls=%d error=%v", calls, err)
	}
	if s.EnabledFor(first) {
		t.Fatal("canceled mutation enabled old pair")
	}
	if _, err := s.Pair(first); err == nil {
		t.Fatal("canceled mutation retained old binding")
	}
}

func TestDeliverySettingsScenarioRestartAndRestoreRequireFreshProbe(t *testing.T) {
	var probes int
	prober := settingsScenarioProber(func(context.Context, DeliverySettingsPair) error { probes++; return nil })
	s := settingsScenarioNew(t, settingsScenarioAllow, prober)
	first := settingsScenarioConfigure(t, s, 7001, settingsScenarioRef(1))
	if err := s.Enable(t.Context(), first); err != nil {
		t.Fatal(err)
	}
	oldPair, err := s.Pair(first)
	if err != nil {
		t.Fatal(err)
	}
	s.Reset()
	if s.EnabledFor(first) {
		t.Fatal("restore retained enabled flag")
	}
	if _, err := s.Pair(first); err == nil {
		t.Fatal("restore retained pair")
	}
	restored := settingsScenarioConfigure(t, s, oldPair.ChatID, oldPair.TokenRef)
	if restored == first || s.EnabledFor(restored) || probes != 1 {
		t.Fatal("metadata restore reused version, approval, or probe")
	}
	if err := s.Enable(t.Context(), first); err == nil {
		t.Fatal("restored config accepted old approval")
	}
	reopened := settingsScenarioNew(t, settingsScenarioAllow, prober)
	fresh := settingsScenarioConfigure(t, reopened, oldPair.ChatID, oldPair.TokenRef)
	if reopened.EnabledFor(first) || reopened.EnabledFor(fresh) || probes != 1 {
		t.Fatal("reopened settings inherited approval")
	}
	if err := reopened.Enable(t.Context(), fresh); err != nil {
		t.Fatal(err)
	}
	if probes != 2 {
		t.Fatal("reopened settings skipped fresh probe")
	}
}

func TestDeliverySettingsScenarioConcurrentReadersNeverMixMetadata(t *testing.T) {
	s := settingsScenarioNew(t, settingsScenarioAllow, func(context.Context, DeliverySettingsPair) error { return nil })
	const count = 24
	versions := make(chan DeliveryPairVersion, count)
	errs := make(chan string, count)
	var readers sync.WaitGroup
	for i := int64(1); i <= count; i++ {
		v := settingsScenarioConfigure(t, s, 8000+i, settingsScenarioRef(i))
		versions <- v
		readers.Add(1)
		go func(v DeliveryPairVersion, chat, rev int64) {
			defer readers.Done()
			p, err := s.Pair(v)
			if err != nil {
				return
			}
			if p.Version != v || p.ChatID != chat || p.TokenRef != settingsScenarioRef(rev) {
				errs <- "concurrent reader received mixed metadata"
			}
		}(v, 8000+i, i)
	}
	readers.Wait()
	close(errs)
	for err := range errs {
		t.Error(err)
	}
	close(versions)
	seen := map[DeliveryPairVersion]bool{}
	for v := range versions {
		if seen[v] {
			t.Fatal("duplicate published marker")
		}
		seen[v] = true
	}
}

func TestDeliverySettingsScenarioDebugFormattingDoesNotExposePair(t *testing.T) {
	s := settingsScenarioNew(t, settingsScenarioAllow, func(context.Context, DeliverySettingsPair) error { return nil })
	v := settingsScenarioConfigure(t, s, 987654321, settingsScenarioRef(17))
	p, err := s.Pair(v)
	if err != nil {
		t.Fatal(err)
	}
	for _, value := range []any{s, p, &p, v} {
		got := fmt.Sprintf("%v %+v %#v %s", value, value, value, value)
		for _, private := range []string{"987654321", settingsScenarioRef(17).ID} {
			if strings.Contains(got, private) {
				t.Fatal("debug formatter exposed settings metadata")
			}
		}
	}
}

func TestDeliverySettingsScenarioRejectsForeignOrSkippedCredentialRevision(t *testing.T) {
	refs := []struct {
		name string
		ref  mimcrypto.TelegramTokenRef
	}{
		{"same", settingsScenarioRef(4)}, {"older", settingsScenarioRef(3)}, {"skipped", settingsScenarioRef(6)},
		{"foreign ID", mimcrypto.TelegramTokenRef{ID: "00000000-0000-4000-8000-000000000002", Revision: 5}},
	}
	for _, tc := range refs {
		t.Run(tc.name, func(t *testing.T) {
			s := settingsScenarioNew(t, settingsScenarioAllow, func(context.Context, DeliverySettingsPair) error { return nil })
			first := settingsScenarioConfigure(t, s, 7001, settingsScenarioRef(4))
			next, err := s.ChangeToken(t.Context(), first, 7001, func(context.Context, mimcrypto.TelegramTokenRef) (mimcrypto.TelegramTokenRef, error) {
				return tc.ref, nil
			})
			if err == nil || next != (DeliveryPairVersion{}) {
				t.Fatal("non-CAS revision bound")
			}
			if s.EnabledFor(first) {
				t.Fatal("rejected revision inherited grant")
			}
			if _, err := s.Pair(first); err == nil {
				t.Fatal("rejected revision restored old metadata")
			}
		})
	}
}

func TestDeliverySettingsScenarioFirstCredentialCreationIsDisabledUntilSeparateProbe(t *testing.T) {
	var checks []DeliveryPairVersion
	var probes []DeliverySettingsPair
	s := settingsScenarioNew(t, func(_ context.Context, v DeliveryPairVersion) error { checks = append(checks, v); return nil }, func(_ context.Context, p DeliverySettingsPair) error { probes = append(probes, p); return nil })
	v, err := s.ChangeToken(t.Context(), DeliveryPairVersion{}, 7001, func(_ context.Context, old mimcrypto.TelegramTokenRef) (mimcrypto.TelegramTokenRef, error) {
		if old != (mimcrypto.TelegramTokenRef{}) {
			t.Fatal("initial creation was passed an existing reference")
		}
		return settingsScenarioRef(1), nil
	})
	if err != nil {
		t.Fatal(err)
	}
	if len(checks) != 2 || checks[0] != (v) || checks[1] != v || v == (DeliveryPairVersion{}) {
		t.Fatal("first credential creation lacked two exact-operation authorizations")
	}
	if len(probes) != 0 || s.EnabledFor(v) {
		t.Fatal("credential creation implicitly probed or enabled")
	}
	settingsScenarioPair(t, s, v, 7001, settingsScenarioRef(1))
	if err := s.Enable(t.Context(), v); err != nil {
		t.Fatal(err)
	}
	if len(checks) != 4 || len(probes) != 1 || probes[0].TokenRef != settingsScenarioRef(1) || probes[0].ChatID != 7001 || probes[0].Version != v || !s.EnabledFor(v) {
		t.Fatal("activation did not separately authorize and probe exact created pair")
	}
}
