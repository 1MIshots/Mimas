package backup

import (
	"context"
	"fmt"
	"io"

	"github.com/1mishots/mimas/panel/internal/auth"
)

// DeliveryPrincipalResolver must retrieve the authenticated principal of the
// same request/session on both calls and check that its account/role are still
// current. It must not build a principal from untrusted role or MFA input.
type DeliveryPrincipalResolver interface {
	ResolveDeliveryPrincipal(context.Context) (auth.Principal, error)
}

// DeliveryConfirmationChecker is the existing dangerous-operation check
// implemented by auth.Service.Confirmed. It reads, not creates, a recent TOTP
// confirmation for the full session.
type DeliveryConfirmationChecker interface {
	Confirmed(context.Context, auth.Principal) (bool, error)
}

// ConfirmedDeliveryAdmin uses the application's authenticated principal and
// existing confirmation service; it does not create a session or verify TOTP
// itself. No authenticated route is wired by this adapter.
type ConfirmedDeliveryAdmin struct {
	principal DeliveryPrincipalResolver
	confirmed DeliveryConfirmationChecker
}

var _ DeliveryAdminAuthorizer = (*ConfirmedDeliveryAdmin)(nil)
var _ DeliveryConfirmationChecker = (*auth.Service)(nil)

func NewConfirmedDeliveryAdmin(principal DeliveryPrincipalResolver, confirmed DeliveryConfirmationChecker) (*ConfirmedDeliveryAdmin, error) {
	if nilActivationDependency(principal) || nilActivationDependency(confirmed) {
		return nil, ErrActivationConfiguration
	}
	return &ConfirmedDeliveryAdmin{principal: principal, confirmed: confirmed}, nil
}

func (*ConfirmedDeliveryAdmin) Format(s fmt.State, _ rune) {
	_, _ = io.WriteString(s, "[backup delivery authorization redacted]")
}

func (a *ConfirmedDeliveryAdmin) AuthorizeDeliveryActivation(ctx context.Context, version DeliveryPairVersion) error {
	if a == nil || a.principal == nil || a.confirmed == nil || ctx == nil || version == (DeliveryPairVersion{}) {
		return ErrActivationConfiguration
	}
	if ctx.Err() != nil {
		return ErrActivationCanceled
	}
	p, err := a.principal.ResolveDeliveryPrincipal(ctx)
	if err != nil || p.Kind != auth.KindSession || p.Stage != auth.StageFull || p.Role != auth.RoleAdministrator || p.AdminID == "" || p.CredentialID == "" {
		return ErrActivationDenied
	}
	if ctx.Err() != nil {
		return ErrActivationCanceled
	}
	ok, err := a.confirmed.Confirmed(ctx, p)
	if ctx.Err() != nil {
		return ErrActivationCanceled
	}
	if err != nil || !ok {
		return ErrActivationDenied
	}
	return nil
}

// DeliveryProbeClientResolver must resolve the requested revision and the
// corresponding immutable client atomically, without relabelling a newer
// pair with the requested version or caching decrypted credentials here.
type DeliveryProbeClientResolver interface {
	ResolveDeliveryProbeClient(context.Context, DeliveryPairVersion) (DeliveryPairVersion, *TelegramClient, error)
}

// TelegramDeliveryProber uses the existing transport's exact numeric chat ID
// and private receipt validation. It only sends the fixed harmless probe, not
// archives or metadata. It never retains the resolved client or credentials.
type TelegramDeliveryProber struct {
	resolver DeliveryProbeClientResolver
}

var _ DeliveryProber = (*TelegramDeliveryProber)(nil)

func NewTelegramDeliveryProber(resolver DeliveryProbeClientResolver) (*TelegramDeliveryProber, error) {
	if nilActivationDependency(resolver) {
		return nil, ErrActivationConfiguration
	}
	return &TelegramDeliveryProber{resolver: resolver}, nil
}

func (*TelegramDeliveryProber) Format(s fmt.State, _ rune) {
	_, _ = io.WriteString(s, "[backup delivery probe redacted]")
}

func (p *TelegramDeliveryProber) ProbeDeliveryPair(ctx context.Context, version DeliveryPairVersion) (DeliveryPairVersion, error) {
	if p == nil || p.resolver == nil || ctx == nil || version == (DeliveryPairVersion{}) {
		return DeliveryPairVersion{}, ErrActivationConfiguration
	}
	if ctx.Err() != nil {
		return DeliveryPairVersion{}, ErrActivationCanceled
	}
	resolved, client, err := p.resolver.ResolveDeliveryProbeClient(ctx, version)
	if ctx.Err() != nil {
		return DeliveryPairVersion{}, ErrActivationCanceled
	}
	if err != nil || resolved != version || client == nil || client.http == nil || client.chatID <= 0 {
		return DeliveryPairVersion{}, ErrActivationProbe
	}
	if _, err = client.sendText(ctx, telegramProbeText); err != nil {
		return DeliveryPairVersion{}, ErrActivationProbe
	}
	if ctx.Err() != nil {
		return DeliveryPairVersion{}, ErrActivationCanceled
	}
	return resolved, nil
}
