package quota

import (
	"errors"
	"time"
)

// Entitlement is the panel's current view of the user's right (§7.2).
type Entitlement struct {
	Version    uint64
	Active     bool
	ValidUntil time.Time
}

// Errors for authorization renewal.
var (
	ErrRevoked        = errors.New("entitlement revoked or expired")
	ErrClockUntrusted = errors.New("clock not trusted: authorization is not extended")
)

// Authorizer issues AuthLeases. It runs on the panel only.
type Authorizer struct {
	TTL         time.Duration
	Entitlement func() Entitlement
}

// Renew issues a fresh AuthLease for a node.
// The expiry never passes the entitlement's own end; revoked rights and an
// untrusted clock get no extension.
func (a *Authorizer) Renew(node string, now time.Time, clockTrusted bool) (AuthLease, error) {
	if !clockTrusted {
		return AuthLease{}, ErrClockUntrusted
	}
	e := a.Entitlement()
	if !e.Active || !now.Before(e.ValidUntil) {
		return AuthLease{}, ErrRevoked
	}
	exp := now.Add(a.TTL)
	if e.ValidUntil.Before(exp) {
		exp = e.ValidUntil
	}
	return AuthLease{Node: node, EntitlementVersion: e.Version, Issued: now, Expires: exp}, nil
}
