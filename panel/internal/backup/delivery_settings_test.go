package backup

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"testing"

	tokencrypto "github.com/1mishots/mimas/panel/internal/crypto"
)

type settingsUnitProbe func(context.Context, DeliverySettingsPair) error

func (f settingsUnitProbe) ProbeDeliverySettings(ctx context.Context, p DeliverySettingsPair) error {
	return f(ctx, p)
}
func settingsUnitRef(rev int64) tokencrypto.TelegramTokenRef {
	return tokencrypto.TelegramTokenRef{ID: "00000000-0000-4000-8000-000000000001", Revision: rev}
}
func settingsUnitNew(t *testing.T) *DeliverySettings {
	t.Helper()
	s, err := NewDeliverySettings(activationTestAuth(activationTestAllow), settingsUnitProbe(func(context.Context, DeliverySettingsPair) error { return nil }))
	if err != nil {
		t.Fatal(err)
	}
	return s
}

func TestDeliverySettingsConstructorAndFormatting(t *testing.T) {
	var p *settingsUnitProbe
	for _, test := range []struct {
		a DeliveryAdminAuthorizer
		p DeliverySettingsProber
	}{{nil, nil}, {activationTestAuth(activationTestAllow), p}, {activationTestAuth(nil), settingsUnitProbe(nil)}} {
		if s, err := NewDeliverySettings(test.a, test.p); s != nil || err != ErrActivationConfiguration {
			t.Fatalf("invalid constructor: %v", err)
		}
	}
	s := settingsUnitNew(t)
	if s.EnabledFor(DeliveryPairVersion{1}) {
		t.Fatal("new settings active")
	}
	pair := DeliverySettingsPair{Version: DeliveryPairVersion{3}, ChatID: 1234567, TokenRef: settingsUnitRef(42)}
	for _, v := range []any{s, pair} {
		for _, verb := range []string{"%v", "%+v", "%#v", "%s"} {
			out := fmt.Sprintf(verb, v)
			if strings.Contains(out, "1234567") || strings.Contains(out, settingsUnitRef(42).ID) || !strings.Contains(out, "redacted") {
				t.Fatalf("format leaks: %s", out)
			}
		}
	}
}

func TestDeliverySettingsRefValidation(t *testing.T) {
	good := settingsUnitRef(1)
	if !validDeliverySettingsRef(good) {
		t.Fatal("valid vault ref refused")
	}
	for _, bad := range []tokencrypto.TelegramTokenRef{{}, {ID: good.ID, Revision: 0}, {ID: good.ID, Revision: -1}, {ID: "../../not-a-reference", Revision: 1}, {ID: "00000000-0000-1000-8000-000000000001", Revision: 1}, {ID: "00000000-0000-4000-7000-000000000001", Revision: 1}, {ID: "0000000G-0000-4000-8000-000000000001", Revision: 1}} {
		if validDeliverySettingsRef(bad) {
			t.Fatal("malformed ref accepted")
		}
	}
}

func TestDeliverySettingsNoopOrFailedVaultWriteCannotRebind(t *testing.T) {
	for _, test := range []struct {
		name string
		ref  tokencrypto.TelegramTokenRef
		err  error
	}{{"no-op", settingsUnitRef(1), nil}, {"write-error", settingsUnitRef(2), errors.New("synthetic private detail")}, {"bad-ref", tokencrypto.TelegramTokenRef{}, nil}} {
		t.Run(test.name, func(t *testing.T) {
			s := settingsUnitNew(t)
			ctx := context.Background()
			v, err := s.Configure(ctx, 101, settingsUnitRef(1))
			if err != nil {
				t.Fatal(err)
			}
			if err = s.Enable(ctx, v); err != nil {
				t.Fatal(err)
			}
			got, err := s.ChangeToken(ctx, v, 102, func(_ context.Context, old tokencrypto.TelegramTokenRef) (tokencrypto.TelegramTokenRef, error) {
				if s.EnabledFor(v) {
					t.Fatal("write began before revocation")
				}
				if _, err := s.Pair(v); err != ErrActivationStale {
					t.Fatalf("old ref remains exposed: %v", err)
				}
				if old != settingsUnitRef(1) {
					t.Fatal("wrong old ref")
				}
				return test.ref, test.err
			})
			if got != (DeliveryPairVersion{}) || err != ErrActivationConfiguration {
				t.Fatalf("unsafe result: %v", err)
			}
			if s.EnabledFor(v) {
				t.Fatal("failed write re-enabled")
			}
			if _, err = s.Pair(v); err != ErrActivationStale {
				t.Fatal("failed write rebound pair")
			}
		})
	}
}

func TestDeliverySettingsPendingWriteFailsFast(t *testing.T) {
	s := settingsUnitNew(t)
	ctx := context.Background()
	entered := make(chan struct{})
	release := make(chan struct{})
	done := make(chan error, 1)
	go func() {
		_, err := s.ChangeToken(ctx, DeliveryPairVersion{}, 101, func(context.Context, tokencrypto.TelegramTokenRef) (tokencrypto.TelegramTokenRef, error) {
			close(entered)
			<-release
			return settingsUnitRef(1), nil
		})
		done <- err
	}()
	<-entered
	if _, err := s.ChangeToken(ctx, DeliveryPairVersion{}, 101, func(context.Context, tokencrypto.TelegramTokenRef) (tokencrypto.TelegramTokenRef, error) {
		t.Error("second write executed")
		return settingsUnitRef(2), nil
	}); err != ErrActivationBusy {
		t.Errorf("busy: %v", err)
	}
	if err := s.Enable(ctx, DeliveryPairVersion{1}); err != ErrActivationBusy {
		t.Errorf("pending enable: %v", err)
	}
	s.Disable()
	close(release)
	if err := <-done; err != ErrActivationStale {
		t.Fatalf("late write: %v", err)
	}
}

func TestDeliverySettingsCancelledWriterKeepsNoBinding(t *testing.T) {
	s := settingsUnitNew(t)
	ctx, cancel := context.WithCancel(context.Background())
	got, err := s.ChangeToken(ctx, DeliveryPairVersion{}, 101, func(context.Context, tokencrypto.TelegramTokenRef) (tokencrypto.TelegramTokenRef, error) {
		cancel()
		return settingsUnitRef(1), nil
	})
	if err != ErrActivationCanceled || got != (DeliveryPairVersion{}) {
		t.Fatalf("canceled write: %v", err)
	}
	if _, err = s.Pair(DeliveryPairVersion{1}); err != ErrActivationStale {
		t.Fatal("canceled write bound")
	}
}

func TestDeliverySettingsNilAndZeroValues(t *testing.T) {
	ctx := context.Background()
	for _, s := range []*DeliverySettings{nil, {}} {
		if s.EnabledFor(DeliveryPairVersion{1}) {
			t.Fatal("zero settings active")
		}
		if _, err := s.Configure(ctx, 101, settingsUnitRef(1)); err != ErrActivationConfiguration {
			t.Fatalf("configure: %v", err)
		}
		if err := s.Enable(ctx, DeliveryPairVersion{1}); err != ErrActivationConfiguration {
			t.Fatalf("enable: %v", err)
		}
		if _, err := s.ChangeToken(ctx, DeliveryPairVersion{}, 101, func(context.Context, tokencrypto.TelegramTokenRef) (tokencrypto.TelegramTokenRef, error) {
			t.Error("zero writer called")
			return settingsUnitRef(1), nil
		}); err != ErrActivationConfiguration {
			t.Fatalf("change: %v", err)
		}
		s.Reset()
		s.Disable()
	}
}

func TestDeliverySettingsRotationMatchesVaultCAS(t *testing.T) {
	old := settingsUnitRef(2)
	next := settingsUnitRef(3)
	for _, test := range []struct {
		name      string
		old, next tokencrypto.TelegramTokenRef
		want      bool
	}{
		{"create", tokencrypto.TelegramTokenRef{}, settingsUnitRef(1), true},
		{"rotate", old, next, true},
		{"create-not-first", tokencrypto.TelegramTokenRef{}, next, false},
		{"no-op", old, old, false},
		{"rollback", old, settingsUnitRef(1), false},
		{"skipped-revision", old, settingsUnitRef(4), false},
		{"foreign-row", old, tokencrypto.TelegramTokenRef{ID: "00000000-0000-4000-8000-000000000002", Revision: 3}, false},
		{"overflow", settingsUnitRef(1<<63 - 1), settingsUnitRef(1), false},
	} {
		t.Run(test.name, func(t *testing.T) {
			if got := validDeliverySettingsRotation(test.old, test.next); got != test.want {
				t.Fatalf("rotation match: got %v want %v", got, test.want)
			}
		})
	}
}
