// Package access is the Access State of an engine instance (ADR-0011,
// ADR-0020): the set of rights a node applies, its canonical bytes and hash,
// and the operations of a delta. The panel and the test agent share it; the
// canonical bytes are pinned by a golden test so that a change on both sides
// at once does not go unnoticed.
package access

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"slices"
	"time"
)

// TimeLayout is the canonical form of valid_until: UTC, microseconds.
const TimeLayout = "2006-01-02T15:04:05.000000Z"

// Op kinds of a delta.
const (
	OpPut    = "put"
	OpRemove = "remove"
)

var (
	ErrInvalid  = errors.New("invalid access state")
	uuidPattern = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
)

// Entry is one right in the set: an active entitlement.
type Entry struct {
	EntitlementID string  `json:"entitlement_id"`
	UserID        string  `json:"user_id"`
	Version       int64   `json:"version"`
	ValidUntil    *string `json:"valid_until"` // TimeLayout, or null
	QuotaBytes    *int64  `json:"quota_bytes"` // null: no quota
}

// NewEntry builds an entry with valid_until in its canonical form.
func NewEntry(entitlementID, userID string, version int64, validUntil *time.Time, quotaBytes *int64) Entry {
	e := Entry{EntitlementID: entitlementID, UserID: userID, Version: version, QuotaBytes: quotaBytes}
	if validUntil != nil {
		v := validUntil.UTC().Truncate(time.Microsecond).Format(TimeLayout)
		e.ValidUntil = &v
	}
	return e
}

// Validate checks an entry received from the other side.
func (e Entry) Validate() error {
	switch {
	case !uuidPattern.MatchString(e.EntitlementID) || !uuidPattern.MatchString(e.UserID):
		return fmt.Errorf("%w: entitlement_id and user_id must be lowercase UUIDs", ErrInvalid)
	case e.Version < 1:
		return fmt.Errorf("%w: version must be positive", ErrInvalid)
	case e.QuotaBytes != nil && *e.QuotaBytes < 0:
		return fmt.Errorf("%w: quota_bytes must not be negative", ErrInvalid)
	}
	if e.ValidUntil != nil {
		// The layout has exactly six fraction digits and a literal Z, so a
		// value that parses is in canonical form.
		if _, err := time.Parse(TimeLayout, *e.ValidUntil); err != nil {
			return fmt.Errorf("%w: valid_until must be UTC with microseconds (%s)", ErrInvalid, TimeLayout)
		}
	}
	return nil
}

// Line is the canonical JSON of the entry: compact, the fields in a fixed
// order (encoding/json keeps the struct order), no HTML escaping, no
// trailing newline.
func (e Entry) Line() []byte {
	var b bytes.Buffer
	enc := json.NewEncoder(&b)
	enc.SetEscapeHTML(false)
	_ = enc.Encode(e) // an Entry always encodes
	return bytes.TrimSuffix(b.Bytes(), []byte{'\n'})
}

// Set is the Access State of one engine instance, by entitlement id.
type Set map[string]Entry

// Entries returns the entries in canonical order.
func (s Set) Entries() []Entry {
	out := make([]Entry, 0, len(s))
	for _, e := range s {
		out = append(out, e)
	}
	slices.SortFunc(out, func(a, b Entry) int {
		switch {
		case a.EntitlementID < b.EntitlementID:
			return -1
		case a.EntitlementID > b.EntitlementID:
			return 1
		}
		return 0
	})
	return out
}

// Canonical is the bytes the hash covers: each entry's canonical JSON
// followed by a newline, in increasing entitlement_id order. An empty set is
// empty bytes.
func (s Set) Canonical() []byte {
	var b bytes.Buffer
	for _, e := range s.Entries() {
		b.Write(e.Line())
		b.WriteByte('\n')
	}
	return b.Bytes()
}

// Hash is the lowercase hex SHA-256 of Canonical.
func (s Set) Hash() string {
	sum := sha256.Sum256(s.Canonical())
	return hex.EncodeToString(sum[:])
}

// FromEntries builds a set, refusing invalid or repeated entries.
func FromEntries(entries []Entry) (Set, error) {
	s := Set{}
	for _, e := range entries {
		if err := e.Validate(); err != nil {
			return nil, err
		}
		if _, dup := s[e.EntitlementID]; dup {
			return nil, fmt.Errorf("%w: entitlement %s twice", ErrInvalid, e.EntitlementID)
		}
		s[e.EntitlementID] = e
	}
	return s, nil
}

// Op is one change of a delta: put adds or replaces an entry, remove takes
// one out.
type Op struct {
	Op            string `json:"op"`
	Entry         *Entry `json:"entry,omitempty"`
	EntitlementID string `json:"entitlement_id,omitempty"`
}

// Apply returns a copy of s with the ops applied; s is not changed. A
// remove of an absent entry or a put identical to the present one means the
// two sides diverged: an error, after which the node asks for a snapshot.
func (s Set) Apply(ops []Op) (Set, error) {
	out := make(Set, len(s)+len(ops))
	for k, v := range s {
		out[k] = v
	}
	for _, op := range ops {
		switch op.Op {
		case OpPut:
			if op.Entry == nil || op.EntitlementID != "" {
				return nil, fmt.Errorf("%w: put carries an entry only", ErrInvalid)
			}
			if err := op.Entry.Validate(); err != nil {
				return nil, err
			}
			if cur, ok := out[op.Entry.EntitlementID]; ok && bytes.Equal(cur.Line(), op.Entry.Line()) {
				return nil, fmt.Errorf("%w: put of an unchanged entry %s", ErrInvalid, op.Entry.EntitlementID)
			}
			out[op.Entry.EntitlementID] = *op.Entry
		case OpRemove:
			if op.Entry != nil || !uuidPattern.MatchString(op.EntitlementID) {
				return nil, fmt.Errorf("%w: remove carries an entitlement_id only", ErrInvalid)
			}
			if _, ok := out[op.EntitlementID]; !ok {
				return nil, fmt.Errorf("%w: remove of an absent entry %s", ErrInvalid, op.EntitlementID)
			}
			delete(out, op.EntitlementID)
		default:
			return nil, fmt.Errorf("%w: unknown op %q", ErrInvalid, op.Op)
		}
	}
	return out, nil
}
