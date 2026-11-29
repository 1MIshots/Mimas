package journal

import (
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"strconv"
	"strings"
	"time"
)

// AuthorizationLease (MIM-NODE-006, §8.2, strict mode): a time-bounded right to
// serve a user, issued only by the panel and never renewed by the node. The
// node records both the wall clock and the boot clock (time since boot, which
// cannot be set) on receipt. Within one boot the boot clock governs and a
// synchronized wall clock may only shorten the lease; after a reboot only a
// synchronized wall clock counts, otherwise the lease is expired.

var (
	ErrInvalidLease   = errors.New("invalid or older authorization lease")
	ErrClockUntrusted = errors.New("clock not trusted: authorization is not accepted or extended")
	ErrClockSkew      = errors.New("panel deadline is beyond TTL plus allowed clock skew")
	ErrLeaseExpired   = errors.New("authorization lease is missing or expired")
	ErrLeaseValid     = errors.New("authorization lease is still valid")
)

// MaxLeaseTTL and MaxClockSkew bound what the node accepts (A0 values).
const (
	MaxLeaseTTL  = 7 * 24 * time.Hour
	MaxClockSkew = 30 * time.Second
)

// Lease states.
const (
	LeaseNone    = "none"
	LeaseValid   = "valid"
	LeaseWarning = "warning" // from half of the lifetime (§8.2)
	LeaseExpired = "expired"
)

// EventLeaseExpired is the local event recorded when expiry starts a revoke.
const EventLeaseExpired = "lease-expired"

const maxEvents = 256

// Clock is one reading of the node clocks.
type Clock struct {
	Wall       time.Time
	Boot       time.Duration // time since boot, including suspend (/proc/uptime)
	BootID     string        // /proc/sys/kernel/random/boot_id
	WallSynced bool          // wall clock synchronized (e.g. NTPSynchronized=yes)
}

// Lease is an AuthorizationLease as recorded by the node.
type Lease struct {
	User         string        `json:"user"`
	Version      uint64        `json:"entitlement_version"`
	TTL          time.Duration `json:"ttl"`
	Expires      time.Time     `json:"expires"` // panel wall-clock deadline
	ReceivedWall time.Time     `json:"received_wall"`
	ReceivedBoot time.Duration `json:"received_boot"`
	BootID       string        `json:"boot_id"`
}

// LeaseStatus is the evaluated state of a lease.
type LeaseStatus struct {
	State     string        `json:"state"`
	Remaining time.Duration `json:"remaining"`
	Reason    string        `json:"reason,omitempty"`
}

// Event is a durable local record (§8.2: the node stores the event locally).
type Event struct {
	Kind   string        `json:"kind"`
	User   string        `json:"user"`
	Wall   time.Time     `json:"wall"`
	Boot   time.Duration `json:"boot"`
	BootID string        `json:"boot_id"`
	Reason string        `json:"reason"`
}

// NewLease validates a lease received from the panel at node time now.
func NewLease(user string, version uint64, ttl time.Duration, expires time.Time, now Clock) (Lease, error) {
	switch {
	case user == "" || ttl <= 0 || ttl > MaxLeaseTTL:
		return Lease{}, ErrInvalidLease
	case !now.WallSynced || now.BootID == "":
		return Lease{}, ErrClockUntrusted
	case !now.Wall.Before(expires):
		return Lease{}, ErrLeaseExpired
	case expires.After(now.Wall.Add(ttl + MaxClockSkew)):
		return Lease{}, ErrClockSkew
	}
	return Lease{User: user, Version: version, TTL: ttl, Expires: expires,
		ReceivedWall: now.Wall, ReceivedBoot: now.Boot, BootID: now.BootID}, nil
}

// Status evaluates the lease; the earliest applicable deadline wins.
func (l Lease) Status(now Clock) LeaseStatus {
	sameBoot := now.BootID != "" && now.BootID == l.BootID
	if sameBoot && now.Boot < l.ReceivedBoot {
		return LeaseStatus{State: LeaseExpired, Reason: "boot clock went backwards"}
	}
	wallDeadline := l.Expires
	if own := l.ReceivedWall.Add(l.TTL); own.Before(wallDeadline) {
		wallDeadline = own
	}
	wallUsable := now.WallSynced && !now.Wall.Before(l.ReceivedWall)
	var remaining time.Duration
	reason := ""
	switch {
	case sameBoot:
		remaining = l.ReceivedBoot + l.TTL - now.Boot
		if wallUsable {
			remaining = min(remaining, wallDeadline.Sub(now.Wall))
		} else {
			reason = "wall clock not usable; boot clock governs"
		}
	case wallUsable:
		remaining = wallDeadline.Sub(now.Wall)
		reason = "after reboot: synchronized wall clock only"
	default:
		return LeaseStatus{State: LeaseExpired, Reason: "after reboot without a usable synchronized clock"}
	}
	switch {
	case remaining <= 0:
		if reason == "" {
			reason = "lease lifetime ended"
		}
		return LeaseStatus{State: LeaseExpired, Reason: reason}
	case remaining <= l.TTL/2:
		return LeaseStatus{State: LeaseWarning, Remaining: remaining, Reason: reason}
	}
	return LeaseStatus{State: LeaseValid, Remaining: remaining, Reason: reason}
}

// InstallLease durably records a lease from the panel. An older entitlement
// version is refused, and so is a lease for a user whose revoke is pending.
func (j *Journal) InstallLease(l Lease) error {
	if l.User == "" || l.TTL <= 0 {
		return ErrInvalidLease
	}
	if j.state.Revoking[l.User] {
		return ErrRevokePending
	}
	if old, ok := j.state.Leases[l.User]; ok && l.Version < old.Version {
		return fmt.Errorf("%w: version %d older than %d", ErrInvalidLease, l.Version, old.Version)
	}
	next := j.state.clone()
	next.Leases[l.User] = l
	return j.commit(next)
}

// LeaseStatus reports the lease state of one user.
func (j *Journal) LeaseStatus(user string, now Clock) LeaseStatus {
	l, ok := j.state.Leases[user]
	if !ok {
		return LeaseStatus{State: LeaseNone}
	}
	return l.Status(now)
}

func (j *Journal) leaseUsable(user string, now Clock) bool {
	state := j.LeaseStatus(user, now).State
	return state == LeaseValid || state == LeaseWarning
}

// ExpiredUsers lists authorized users without a usable lease. A user already
// revoking may appear; BeginRevokeExpired is idempotent for it.
func (j *Journal) ExpiredUsers(now Clock) []string {
	var out []string
	for _, u := range sortedKeys(j.state.Authorized) {
		if !j.leaseUsable(u, now) {
			out = append(out, u)
		}
	}
	return out
}

// ServableUsers lists users the next engine instance may serve.
func (j *Journal) ServableUsers(now Clock) []string {
	var out []string
	for _, u := range sortedKeys(j.state.Authorized) {
		if !j.state.Revoking[u] && j.leaseUsable(u, now) {
			out = append(out, u)
		}
	}
	return out
}

// AuthorizeLeased authorizes a user only with a usable lease.
func (j *Journal) AuthorizeLeased(user string, now Clock) error {
	if !j.leaseUsable(user, now) {
		return ErrLeaseExpired
	}
	return j.Authorize(user)
}

// BeginRevokeExpired durably records the expiry event and the revoke intent
// in one commit, before rmu.
func (j *Journal) BeginRevokeExpired(user string, now Clock) error {
	if j.leaseUsable(user, now) {
		return ErrLeaseValid
	}
	if !j.state.Authorized[user] {
		return ErrNotAuthorized
	}
	if j.state.Revoking[user] {
		return nil
	}
	status := j.LeaseStatus(user, now)
	reason := status.Reason
	if status.State == LeaseNone {
		reason = "no authorization lease"
	}
	next := j.state.clone()
	next.Revoking[user] = true
	next.Events = append(next.Events, Event{Kind: EventLeaseExpired, User: user, Wall: now.Wall,
		Boot: now.Boot, BootID: now.BootID, Reason: reason})
	if len(next.Events) > maxEvents {
		next.Events = next.Events[len(next.Events)-maxEvents:]
		next.EventsTruncated = true
	}
	return j.commit(next)
}

// Events returns the durable local event log.
func (j *Journal) Events() []Event { return append([]Event(nil), j.state.Events...) }

// EventsTruncated reports that older events were dropped from the bounded log.
func (j *Journal) EventsTruncated() bool { return j.state.EventsTruncated }

// ParseUptime reads the first field of /proc/uptime ("seconds.hundredths"),
// the Linux boot clock that includes suspend and cannot be set by users.
func ParseUptime(text string) (time.Duration, error) {
	fields := strings.Fields(text)
	if len(fields) == 0 {
		return 0, errors.New("empty uptime")
	}
	whole, fraction, ok := strings.Cut(fields[0], ".")
	if !ok || len(fraction) != 2 || whole == "" {
		return 0, errors.New("uptime must be seconds with two decimals")
	}
	seconds, err := strconv.ParseUint(whole, 10, 63)
	if err != nil {
		return 0, err
	}
	hundredths, err := strconv.ParseUint(fraction, 10, 8)
	if err != nil {
		return 0, err
	}
	if seconds > uint64(math.MaxInt64/int64(time.Second))-1 {
		return 0, errors.New("uptime out of range")
	}
	return time.Duration(seconds)*time.Second + time.Duration(hundredths)*10*time.Millisecond, nil
}

type engineLease struct {
	NotAfterBootMS int64 `json:"not_after_boot_ms"`
}

type engineLeaseFile struct {
	Format int                    `json:"format"`
	BootID string                 `json:"boot_id"`
	Users  map[string]engineLease `json:"users"`
}

// SyncEngineLeases renders the lease file enforced by the maintained Xray
// build (ADR-0010): every servable user with its deadline on the current boot
// clock. A lease first seen in a new boot (valid on the synchronized wall
// clock) is durably rebound to this boot clock first, so a later wall-clock
// setback cannot extend it.
func (j *Journal) SyncEngineLeases(now Clock) ([]byte, error) {
	if now.BootID == "" {
		return nil, ErrClockUntrusted
	}
	next := j.state.clone()
	changed := false
	for user, l := range next.Leases {
		if l.BootID == now.BootID {
			continue
		}
		if state := l.Status(now).State; state != LeaseValid && state != LeaseWarning {
			continue
		}
		l.BootID = now.BootID
		l.ReceivedBoot = now.Boot - now.Wall.Sub(l.ReceivedWall)
		next.Leases[user] = l
		changed = true
	}
	if changed {
		if err := j.commit(next); err != nil {
			return nil, err
		}
	}
	users := map[string]engineLease{}
	for _, u := range j.ServableUsers(now) {
		remaining := j.LeaseStatus(u, now).Remaining
		users[u] = engineLease{NotAfterBootMS: (now.Boot + remaining).Milliseconds()}
	}
	return json.Marshal(engineLeaseFile{Format: 1, BootID: now.BootID, Users: users})
}
