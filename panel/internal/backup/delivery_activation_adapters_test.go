package backup

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"strconv"
	"strings"
	"testing"

	"github.com/1mishots/mimas/panel/internal/auth"
)

type activationTestPrincipalResolver func(context.Context) (auth.Principal, error)

func (f activationTestPrincipalResolver) ResolveDeliveryPrincipal(ctx context.Context) (auth.Principal, error) {
	return f(ctx)
}

type activationTestConfirmation func(context.Context, auth.Principal) (bool, error)

func (f activationTestConfirmation) Confirmed(ctx context.Context, p auth.Principal) (bool, error) {
	return f(ctx, p)
}

type activationTestClientResolver func(context.Context, DeliveryPairVersion) (DeliveryPairVersion, *TelegramClient, error)

func (f activationTestClientResolver) ResolveDeliveryProbeClient(ctx context.Context, v DeliveryPairVersion) (DeliveryPairVersion, *TelegramClient, error) {
	return f(ctx, v)
}

func activationTestAdmin() auth.Principal {
	return auth.Principal{Kind: auth.KindSession, Role: auth.RoleAdministrator, Stage: auth.StageFull, AdminID: "00000000-0000-0000-0000-000000000001", CredentialID: "00000000-0000-0000-0000-000000000002"}
}

func TestDeliveryActivationConfirmedAdminAdapterEnforcesRoleKindStageAndConfirmation(t *testing.T) {
	admin := activationTestAdmin()
	operator, reader, api, incomplete, recovery, unenrolled := admin, admin, admin, admin, admin, admin
	operator.Role = auth.RoleOperator
	reader.Role = auth.RoleReadOnly
	api.Kind = auth.KindAPI
	incomplete.Stage = auth.StageSecondFactor
	recovery.Stage = auth.StageRecovery
	unenrolled.Stage = auth.StageEnrollment
	const rawMarker = "SYNTHETIC_RAW_AUTH_INTERNAL_DIAGNOSTIC"
	for _, tc := range []struct {
		name                   string
		principal              auth.Principal
		confirmed              bool
		resolveErr, confirmErr error
		wantConfirm, wantProbe int
	}{
		{"administrator", admin, true, nil, nil, 2, 1},
		{"operator", operator, true, nil, nil, 0, 0},
		{"read-only", reader, true, nil, nil, 0, 0},
		{"API token", api, true, nil, nil, 0, 0},
		{"second-factor incomplete", incomplete, true, nil, nil, 0, 0},
		{"restore session", recovery, true, nil, nil, 0, 0},
		{"enrollment session", unenrolled, true, nil, nil, 0, 0},
		{"no principal", auth.Principal{}, true, nil, nil, 0, 0},
		{"no fresh confirmation", admin, false, nil, nil, 1, 0},
		{"resolver error", admin, true, errors.New(rawMarker), nil, 0, 0},
		{"confirmation error", admin, true, nil, errors.New(rawMarker), 1, 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var confirmCalls, probes int
			resolver := activationTestPrincipalResolver(func(context.Context) (auth.Principal, error) { return tc.principal, tc.resolveErr })
			confirmer := activationTestConfirmation(func(_ context.Context, p auth.Principal) (bool, error) {
				confirmCalls++
				if p.AdminID != tc.principal.AdminID || p.CredentialID != tc.principal.CredentialID || p.Kind != tc.principal.Kind || p.Stage != tc.principal.Stage || p.Role != tc.principal.Role {
					t.Fatal("confirmation changed authenticated principal")
				}
				return tc.confirmed, tc.confirmErr
			})
			authorizer, err := NewConfirmedDeliveryAdmin(resolver, confirmer)
			if err != nil {
				t.Fatal(err)
			}
			gate, err := NewDeliveryActivation(authorizer, activationTestProbe(func(_ context.Context, v DeliveryPairVersion) (DeliveryPairVersion, error) { probes++; return v, nil }))
			if err != nil {
				t.Fatal(err)
			}
			pair := activationTestVersion(2)
			activationTestConfigure(t, gate, pair)
			err = gate.Enable(t.Context(), pair)
			if tc.wantProbe == 1 {
				if err != nil {
					t.Fatal(err)
				}
			} else {
				activationTestErr(t, err, ErrActivationDenied)
				if strings.Contains(fmt.Sprintf("%v %+v %#v", err, err, err), rawMarker) || errors.Unwrap(err) != nil {
					t.Fatal("authorization diagnostic escaped")
				}
			}
			activationTestEnabled(t, gate, pair, tc.wantProbe == 1)
			if confirmCalls != tc.wantConfirm || probes != tc.wantProbe {
				t.Fatalf("unexpected confirmation/probe counts %d/%d want %d/%d", confirmCalls, probes, tc.wantConfirm, tc.wantProbe)
			}
		})
	}
}

func TestDeliveryActivationTelegramProberAdapterUsesOnlyHarmlessExactPrivateProbe(t *testing.T) {
	const fakeID = telegramTestChat
	for _, tc := range []struct {
		name          string
		clientVersion DeliveryPairVersion
		status        int
		reply         string
		cause         error
		wantCalls     int
		wantOK        bool
	}{
		{"exact private", activationTestVersion(3), 200, fmt.Sprintf(`{"ok":true,"result":{"message_id":12,"chat":{"id":%d,"type":"private"}}}`, fakeID), nil, 1, true},
		{"different private", activationTestVersion(3), 200, fmt.Sprintf(`{"ok":true,"result":{"message_id":12,"chat":{"id":%d,"type":"private"}}}`, fakeID+1), nil, 1, false},
		{"same group", activationTestVersion(3), 200, fmt.Sprintf(`{"ok":true,"result":{"message_id":12,"chat":{"id":%d,"type":"group"}}}`, fakeID), nil, 1, false},
		{"same supergroup", activationTestVersion(3), 200, fmt.Sprintf(`{"ok":true,"result":{"message_id":12,"chat":{"id":%d,"type":"supergroup"}}}`, fakeID), nil, 1, false},
		{"same channel", activationTestVersion(3), 200, fmt.Sprintf(`{"ok":true,"result":{"message_id":12,"chat":{"id":%d,"type":"channel"}}}`, fakeID), nil, 1, false},
		{"string not numeric", activationTestVersion(3), 200, fmt.Sprintf(`{"ok":true,"result":{"message_id":12,"chat":{"id":"%d","type":"private"}}}`, fakeID), nil, 1, false},
		{"missing receipt", activationTestVersion(3), 200, `{"ok":true,"result":{}}`, nil, 1, false},
		{"migration", activationTestVersion(3), 400, `{"ok":false,"parameters":{"migrate_to_chat_id":-1000001}}`, nil, 1, false},
		{"redirect", activationTestVersion(3), 307, "", nil, 1, false},
		{"timeout", activationTestVersion(3), 0, "", fmt.Errorf("%s: %w", telegramTestToken, context.DeadlineExceeded), 1, false},
		{"old resolved version", activationTestVersion(4), 200, `{}`, nil, 0, false},
		{"zero resolved version", DeliveryPairVersion{}, 200, `{}`, nil, 0, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			pair := activationTestVersion(3)
			var calls, resolutions int
			fake := telegramTestTransport(func(r *http.Request) (*http.Response, error) {
				calls++
				telegramAssertURL(t, r, "sendMessage")
				fields, document, name := telegramFields(t, r)
				if len(fields) != 2 || fields["chat_id"] != strconv.FormatInt(fakeID, 10) || fields["text"] != telegramProbeText || len(document) > 0 || name != "" {
					t.Fatal("activation probe includes unexpected data or targets wrong chat")
				}
				if tc.cause != nil {
					return nil, tc.cause
				}
				resp := telegramTestResponse(tc.status, tc.reply)
				if tc.status == 307 {
					resp.Header.Set("Location", "https://external.invalid/"+telegramTestToken)
				}
				return resp, nil
			})
			client, err := newTelegramClient(telegramTestToken, fakeID, fake)
			if err != nil {
				t.Fatal(err)
			}
			prober, err := NewTelegramDeliveryProber(activationTestClientResolver(func(_ context.Context, v DeliveryPairVersion) (DeliveryPairVersion, *TelegramClient, error) {
				resolutions++
				if v != pair {
					t.Fatal("resolved wrong pair version")
				}
				return tc.clientVersion, client, nil
			}))
			if err != nil {
				t.Fatal(err)
			}
			gate, err := NewDeliveryActivation(activationTestAuth(activationTestAllow), prober)
			if err != nil {
				t.Fatal(err)
			}
			activationTestConfigure(t, gate, pair)
			err = gate.Enable(t.Context(), pair)
			if tc.wantOK {
				if err != nil {
					t.Fatal(err)
				}
			} else {
				if err == nil {
					t.Fatal("accepted unsafe probe")
				}
				if strings.Contains(fmt.Sprintf("%v %+v %#v", err, err, err), telegramTestToken) || errors.Unwrap(err) != nil {
					t.Fatal("probe error leaked synthetic token or cause")
				}
			}
			if calls != tc.wantCalls || resolutions != 1 {
				t.Fatalf("probe calls %d/%d want %d/1", calls, resolutions, tc.wantCalls)
			}
			activationTestEnabled(t, gate, pair, tc.wantOK)
		})
	}
}

func TestDeliveryActivationAdaptersRejectNilSourcesWithoutSideEffects(t *testing.T) {
	var resolver activationTestClientResolver
	if p, err := NewTelegramDeliveryProber(resolver); p != nil || err == nil {
		t.Fatal("accepted nil client resolver")
	}
	var principal activationTestPrincipalResolver
	var confirmation activationTestConfirmation
	who := activationTestPrincipalResolver(func(context.Context) (auth.Principal, error) {
		t.Fatal("constructor resolved principal")
		return auth.Principal{}, nil
	})
	check := activationTestConfirmation(func(context.Context, auth.Principal) (bool, error) {
		t.Fatal("constructor checked confirmation")
		return false, nil
	})
	if a, err := NewConfirmedDeliveryAdmin(principal, check); a != nil || err == nil {
		t.Fatal("accepted nil principal resolver")
	}
	if a, err := NewConfirmedDeliveryAdmin(who, confirmation); a != nil || err == nil {
		t.Fatal("accepted nil confirmer")
	}
}

func TestDeliveryActivationProbeResolverFailureIsRedactedAndNoPairReturned(t *testing.T) {
	pair := activationTestVersion(3)
	raw := errors.New("PRIVATE_RESOLVER_DIAGNOSTIC " + telegramTestToken)
	prober, err := NewTelegramDeliveryProber(activationTestClientResolver(func(context.Context, DeliveryPairVersion) (DeliveryPairVersion, *TelegramClient, error) {
		return pair, nil, raw
	}))
	if err != nil {
		t.Fatal(err)
	}
	receipt, err := prober.ProbeDeliveryPair(t.Context(), pair)
	if receipt != (DeliveryPairVersion{}) || err == nil {
		t.Fatal("failed resolver returned proof")
	}
	if errors.Is(err, raw) || errors.Unwrap(err) != nil || strings.Contains(fmt.Sprintf("%v %+v %#v", err, err, err), telegramTestToken) {
		t.Fatal("resolver failure leaks private data")
	}
}
