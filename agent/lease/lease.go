// Package lease checks AuthorizationLease deadlines on a Linux node in the
// strict mode of ADR-0013 (MIM-NODE-006, §8.2): the panel alone issues and
// renews a lease; the node never extends one.
//
// On receipt the node records two clocks: the wall clock, which must be
// synchronized, and the boot clock (/proc/uptime with its boot_id), which
// cannot be set. Within one boot the boot clock governs and a synchronized
// wall clock may only shorten a lease. After a reboot the lease counts only
// on a synchronized wall clock; Rebind then ties it to the new boot clock so
// that a later wall-clock setback cannot extend it. Without such a clock the
// lease is expired. Every doubt narrows access, never widens it.
package lease

import (
	"errors"
	"time"
)

var (
	ErrInvalidLease   = errors.New("lease: invalid authorization lease")
	ErrClockUntrusted = errors.New("lease: node clock not trusted; the lease is not accepted")
	ErrClockSkew      = errors.New("lease: panel deadline is beyond TTL plus the allowed clock skew")
	ErrExpired        = errors.New("lease: authorization lease already expired")
)

// MaxClockSkew is how far the panel deadline may lie beyond the node's own
// receipt time plus TTL (ADR-0013 item 3).
const MaxClockSkew = 30 * time.Second

// State of a lease at one clock reading.
type State string

const (
	Valid   State = "valid"
	Warning State = "warning" // from half of the TTL (§8.2)
	Expired State = "expired"
)

// Clock is one reading of the node clocks (see Reader).
type Clock struct {
	Wall       time.Time     // wall clock, without Go's monotonic reading
	Boot       time.Duration // time since boot, including suspend (/proc/uptime)
	BootID     string        // /proc/sys/kernel/random/boot_id
	WallSynced bool          // the kernel considers the wall clock synchronized
}

// Grant is a lease as issued by the panel.
type Grant struct {
	User    string
	Version uint64        // entitlement version; ordering is the caller's job
	TTL     time.Duration // configured lifetime (ADR-0013 item 6)
	Expires time.Time     // panel wall-clock deadline
}

// Lease is a grant as recorded by the node. It is plain data so the agent
// can store it durably; a stored lease is validated again on every Status.
type Lease struct {
	User         string        `json:"user"`
	Version      uint64        `json:"entitlement_version"`
	TTL          time.Duration `json:"ttl"`
	Expires      time.Time     `json:"expires"`
	ReceivedWall time.Time     `json:"received_wall"`
	BootID       string        `json:"boot_id"`        // boot the two values below belong to
	BoundBoot    time.Duration `json:"bound_boot"`     // boot clock at receipt or rebind
	NotAfterBoot time.Duration `json:"not_after_boot"` // deadline on that boot clock
}

// Status is a lease evaluated at one clock reading.
type Status struct {
	State     State         `json:"state"`
	Remaining time.Duration `json:"remaining"` // zero when expired
	Reason    string        `json:"reason,omitempty"`
}

// Accept validates a grant received at node time now. maxTTL is the
// configured upper bound for a lease lifetime.
func Accept(g Grant, maxTTL time.Duration, now Clock) (Lease, error) {
	wall, expires := now.Wall.Round(0), g.Expires.Round(0)
	switch {
	case maxTTL <= 0 || !validUser(g.User) || g.TTL <= 0 || g.TTL > maxTTL:
		return Lease{}, ErrInvalidLease
	case !now.WallSynced || now.BootID == "" || now.Boot < 0:
		return Lease{}, ErrClockUntrusted
	case !wall.Before(expires):
		return Lease{}, ErrExpired
	case expires.After(wall.Add(g.TTL + MaxClockSkew)):
		return Lease{}, ErrClockSkew
	}
	// The boot deadline is the earlier of the TTL and the panel deadline, so
	// it bounds the lease even when the wall clock later becomes unusable.
	return Lease{User: g.User, Version: g.Version, TTL: g.TTL, Expires: expires, ReceivedWall: wall,
		BootID: now.BootID, BoundBoot: now.Boot, NotAfterBoot: now.Boot + min(g.TTL, expires.Sub(wall))}, nil
}

// validUser accepts the engine user name (the Xray email): 1 to 128
// printable ASCII characters without spaces.
func validUser(user string) bool {
	if len(user) == 0 || len(user) > 128 {
		return false
	}
	for i := 0; i < len(user); i++ {
		if user[i] < '!' || user[i] > '~' {
			return false
		}
	}
	return true
}

func (l Lease) valid() bool {
	return validUser(l.User) && l.TTL > 0 && l.BootID != "" && l.BoundBoot >= 0 &&
		l.NotAfterBoot >= l.BoundBoot && l.NotAfterBoot-l.BoundBoot <= l.TTL
}

func expired(reason string) Status { return Status{State: Expired, Reason: reason} }

// Status evaluates the lease; the earliest applicable deadline wins.
func (l Lease) Status(now Clock) Status {
	if !l.valid() {
		return expired("invalid lease record")
	}
	if now.BootID == "" {
		return expired("boot unknown")
	}
	wallDeadline := l.Expires
	if own := l.ReceivedWall.Add(l.TTL); own.Before(wallDeadline) {
		wallDeadline = own
	}
	wall := now.Wall.Round(0)
	// A wall clock behind the receipt was set back: it is not used.
	wallUsable := now.WallSynced && !wall.Before(l.ReceivedWall)
	var remaining time.Duration
	reason := ""
	switch {
	case now.BootID == l.BootID:
		if now.Boot < l.BoundBoot {
			return expired("boot clock went backwards")
		}
		remaining = l.NotAfterBoot - now.Boot
		if wallUsable {
			remaining = min(remaining, wallDeadline.Sub(wall))
		} else {
			reason = "wall clock not usable; boot clock governs"
		}
	case wallUsable:
		remaining = wallDeadline.Sub(wall)
		reason = "after reboot: synchronized wall clock only"
	default:
		return expired("after reboot without a usable synchronized clock")
	}
	switch {
	case remaining <= 0:
		if reason == "" {
			reason = "lease lifetime ended"
		}
		return expired(reason)
	case remaining <= l.TTL/2:
		return Status{State: Warning, Remaining: remaining, Reason: reason}
	}
	return Status{State: Valid, Remaining: remaining, Reason: reason}
}

// Rebind ties a lease recorded in an earlier boot to the current boot clock,
// at the deadline the synchronized wall clock gives now. The caller stores
// the result durably before relying on it.
//
// A lease that a usable wall clock shows as ended is rebound as expired, so
// a later setback of the wall clock cannot revive it in this boot. With an
// unusable clock nothing is rebound (changed is false): the lease stays
// expired until a synchronized clock can tell. changed is also false when
// the lease already belongs to this boot or the record is invalid.
func (l Lease) Rebind(now Clock) (out Lease, changed bool) {
	if now.BootID == "" || now.BootID == l.BootID || !l.valid() {
		return l, false
	}
	s := l.Status(now)
	if s.State == Expired && (!now.WallSynced || now.Wall.Round(0).Before(l.ReceivedWall)) {
		return l, false
	}
	l.BootID, l.BoundBoot, l.NotAfterBoot = now.BootID, now.Boot, now.Boot+s.Remaining
	return l, true
}

// EngineDeadline is the deadline on the current boot clock for the lease
// file enforced by the maintained Xray build (ADR-0010). It is given only
// for a usable lease bound to the current boot: rebind first after a reboot.
func (l Lease) EngineDeadline(now Clock) (time.Duration, bool) {
	if now.BootID == "" || now.BootID != l.BootID {
		return 0, false
	}
	s := l.Status(now)
	if s.State == Expired {
		return 0, false
	}
	return now.Boot + s.Remaining, true
}
