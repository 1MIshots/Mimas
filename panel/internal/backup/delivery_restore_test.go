package backup

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"sync/atomic"
	"testing"
)

type restoreUnitQueue func() error

func (f restoreUnitQueue) Disable() error { return f() }

func restoreUnitNew(t *testing.T, queue DeliveryQueueSuspender) *DeliveryRestoreBoundary {
	t.Helper()
	b, err := NewDeliveryRestoreBoundary(activationTestAuth(activationTestAllow), settingsUnitProbe(func(context.Context, DeliverySettingsPair) error { return nil }), queue)
	if err != nil {
		t.Fatal(err)
	}
	return b
}
func restoreUnitMetadata(context.Context) (DeliveryRestoreMetadata, error) {
	return DeliveryRestoreMetadata{ChatID: 7654321, TokenRef: settingsUnitRef(17)}, nil
}

func TestDeliveryRestoreConstructorContract(t *testing.T) {
	auth := activationTestAuth(activationTestAllow)
	probe := settingsUnitProbe(func(context.Context, DeliverySettingsPair) error { return nil })
	var typedNil restoreUnitQueue
	for _, q := range []DeliveryQueueSuspender{nil, typedNil} {
		if b, err := NewDeliveryRestoreBoundary(auth, probe, q); b != nil || err != ErrActivationConfiguration {
			t.Fatalf("invalid dependency: %v", err)
		}
	}
	called := false
	if b, err := NewDeliveryRestoreBoundary(nil, probe, restoreUnitQueue(func() error { called = true; return nil })); b != nil || err != ErrActivationConfiguration || called {
		t.Fatal("invalid authorizer reached queue")
	}
	if b, err := NewDeliveryRestoreBoundary(auth, nil, restoreUnitQueue(func() error { called = true; return nil })); b != nil || err != ErrActivationConfiguration || called {
		t.Fatal("invalid prober reached queue")
	}
	if b, err := NewDeliveryRestoreBoundary(auth, probe, restoreUnitQueue(func() error { return errors.New("synthetic secret") })); b != nil || err != ErrDeliveryRestoreSuspend {
		t.Fatal("queue failure accepted or disclosed")
	}
}

func TestDeliveryRestoreLoadCreatesFreshDisabledBinding(t *testing.T) {
	var suspends atomic.Int32
	b := restoreUnitNew(t, restoreUnitQueue(func() error { suspends.Add(1); return nil }))
	if suspends.Load() != 1 {
		t.Fatal("constructor did not suspend")
	}
	v, err := b.Load(context.Background(), restoreUnitMetadata)
	if err != nil {
		t.Fatal(err)
	}
	pair, err := b.Pair(v)
	if err != nil || pair.Version != v || pair.ChatID != 7654321 || pair.TokenRef != settingsUnitRef(17) {
		t.Fatal("wrong immutable binding")
	}
	if b.EnabledFor(v) || suspends.Load() != 2 {
		t.Fatal("load activated or did not suspend")
	}
	if err := b.Enable(context.Background(), v); err != nil || !b.EnabledFor(v) {
		t.Fatal("explicit settings activation failed")
	}
	other, err := b.Load(context.Background(), restoreUnitMetadata)
	if err != nil || other == v || other == (DeliveryPairVersion{}) || b.EnabledFor(v) || b.EnabledFor(other) {
		t.Fatal("identical restored metadata inherited permission")
	}
	if _, err := b.Pair(v); err != ErrActivationStale {
		t.Fatal("old marker resolves")
	}
}

func TestDeliveryRestoreFailureClearsPriorBinding(t *testing.T) {
	for _, tc := range []struct {
		name   string
		ctx    context.Context
		loader DeliveryRestoreLoader
		want   error
	}{
		{"loader error", context.Background(), func(context.Context) (DeliveryRestoreMetadata, error) {
			return DeliveryRestoreMetadata{}, errors.New("synthetic private detail")
		}, ErrDeliveryRestoreLoad},
		{"bad metadata", context.Background(), func(context.Context) (DeliveryRestoreMetadata, error) { return DeliveryRestoreMetadata{}, nil }, ErrActivationConfiguration},
		{"nil loader", context.Background(), nil, ErrActivationConfiguration},
		{"nil context", nil, restoreUnitMetadata, ErrActivationConfiguration},
	} {
		t.Run(tc.name, func(t *testing.T) {
			b := restoreUnitNew(t, restoreUnitQueue(func() error { return nil }))
			v, err := b.Load(context.Background(), restoreUnitMetadata)
			if err != nil {
				t.Fatal(err)
			}
			if err = b.Enable(context.Background(), v); err != nil {
				t.Fatal(err)
			}
			if got, err := b.Load(tc.ctx, tc.loader); got != (DeliveryPairVersion{}) || err != tc.want {
				t.Fatalf("unexpected result %v", err)
			}
			if b.EnabledFor(v) {
				t.Fatal("failed load retained activation")
			}
			if _, err := b.Pair(v); err != ErrActivationStale {
				t.Fatal("failed load retained binding")
			}
		})
	}
	t.Run("canceled still suspends", func(t *testing.T) {
		var suspends int
		b := restoreUnitNew(t, restoreUnitQueue(func() error { suspends++; return nil }))
		ctx, cancel := context.WithCancel(context.Background())
		cancel()
		called := false
		if _, err := b.Load(ctx, func(context.Context) (DeliveryRestoreMetadata, error) { called = true; return restoreUnitMetadata(ctx) }); err != ErrActivationCanceled || called || suspends != 2 {
			t.Fatal("canceled load not fail-closed")
		}
	})
	t.Run("suspend error", func(t *testing.T) {
		var fail bool
		b := restoreUnitNew(t, restoreUnitQueue(func() error {
			if fail {
				return errors.New("private storage location")
			}
			return nil
		}))
		v, err := b.Load(context.Background(), restoreUnitMetadata)
		if err != nil {
			t.Fatal(err)
		}
		if err = b.Enable(context.Background(), v); err != nil {
			t.Fatal(err)
		}
		fail = true
		called := false
		if _, err := b.Load(context.Background(), func(context.Context) (DeliveryRestoreMetadata, error) {
			called = true
			return restoreUnitMetadata(context.Background())
		}); err != ErrDeliveryRestoreSuspend || called {
			t.Fatal("suspension failure not isolated")
		}
		if b.EnabledFor(v) {
			t.Fatal("suspension failure kept settings grant")
		}
	})
}

func TestDeliveryRestoreResetAndFormatting(t *testing.T) {
	b := restoreUnitNew(t, restoreUnitQueue(func() error { return nil }))
	v, err := b.Load(context.Background(), restoreUnitMetadata)
	if err != nil {
		t.Fatal(err)
	}
	if err = b.Enable(context.Background(), v); err != nil {
		t.Fatal(err)
	}
	if err = b.Reset(); err != nil {
		t.Fatal(err)
	}
	if b.EnabledFor(v) {
		t.Fatal("reset retained activation")
	}
	if _, err = b.Pair(v); err != ErrActivationStale {
		t.Fatal("reset retained metadata")
	}
	metadata, _ := restoreUnitMetadata(context.Background())
	for _, value := range []any{b, metadata} {
		for _, verb := range []string{"%v", "%+v", "%#v", "%s"} {
			s := fmt.Sprintf(verb, value)
			if !strings.Contains(s, "redacted") || strings.Contains(s, "7654321") || strings.Contains(s, settingsUnitRef(17).ID) {
				t.Fatal("format disclosed metadata")
			}
		}
	}
}

func TestDeliveryRestoreNilAndZeroValues(t *testing.T) {
	for _, b := range []*DeliveryRestoreBoundary{nil, {}} {
		if _, err := b.Load(context.Background(), restoreUnitMetadata); err != ErrActivationConfiguration {
			t.Fatal("invalid load receiver")
		}
		if err := b.Reset(); err != ErrActivationConfiguration {
			t.Fatal("invalid reset receiver")
		}
		if err := b.Enable(context.Background(), DeliveryPairVersion{1}); err != ErrActivationConfiguration {
			t.Fatal("invalid enable receiver")
		}
		if _, err := b.Pair(DeliveryPairVersion{1}); err != ErrActivationConfiguration {
			t.Fatal("invalid pair receiver")
		}
		if b.EnabledFor(DeliveryPairVersion{1}) {
			t.Fatal("invalid receiver active")
		}
	}
}
