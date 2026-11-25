package compiler

import (
	"encoding/json"
	"fmt"
	"sort"
	"strings"
)

// OpKind is an addressed, typed override operation (§4.1).
type OpKind string

const (
	OpMerge  OpKind = "merge"  // deep-merge an object into the element at Path
	OpSet    OpKind = "set"    // replace the value at Path (explicit full replacement of keyless arrays)
	OpAdd    OpKind = "add"    // insert a new element with a new stable ID
	OpRemove OpKind = "remove" // remove an element by ID
	OpMove   OpKind = "move"   // reorder an element in an ordered collection
)

// Op addresses an element by stable ID, never by position.
//
// Preconditions:
//   - merge/set: Expect is the hash of the current values at every leaf the op
//     touches. If any of those base fields changed, the op conflicts. Changes to
//     other fields or other elements do not conflict (MIM-CFG-005).
//   - remove: Expect is the hash of the whole element body.
//   - move: ExpectPrev is the ID currently preceding the element ("" = first).
//   - add/move: After is the ID the element goes after ("" = first).
type Op struct {
	Kind       OpKind          `json:"op"`
	Collection Collection      `json:"collection"`
	ID         string          `json:"id"`
	Path       string          `json:"path,omitempty"`
	Value      json.RawMessage `json:"value,omitempty"`
	After      *string         `json:"after,omitempty"`
	Expect     string          `json:"expect,omitempty"`
	ExpectPrev *string         `json:"expect_prev,omitempty"`
}

// OverrideSet is a versioned expert layer authored against BaseRevision.
type OverrideSet struct {
	Version      uint64 `json:"version"`
	BaseRevision uint64 `json:"base_revision"`
	Ops          []Op   `json:"ops"`
}

// Forbidden targets. Identity, user access and secrets are not overridable at
// the schema level, independent of any UI (§4.1).
var forbiddenPaths = map[Collection][]string{
	Inbounds:  {"/tag", "/protocol", "/settings/clients", "/streamSettings/realitySettings/privateKey"},
	Outbounds: {"/tag"},
	Rules:     {},
}

// Forbidden key names anywhere inside a value written by an override.
var forbiddenKeys = map[string]bool{
	"clients": true, "privateKey": true, "password": true, "secretKey": true, "preSharedKey": true,
}

// Apply runs all ops in order on d. It is all-or-nothing: on error d is left
// unchanged.
func (s *OverrideSet) Apply(d *Doc) error {
	work := d.Clone()
	for i, op := range s.Ops {
		if err := applyOp(work, op); err != nil {
			return fmt.Errorf("override op %d (%s %s %q %s): %w", i, op.Kind, op.Collection, op.ID, op.Path, err)
		}
	}
	*d = *work
	return nil
}

// Author fills the precondition of op from the current document, the way an
// editor would when the operator saves an expert change.
func Author(d *Doc, op Op) (Op, error) {
	els, err := d.collection(op.Collection)
	if err != nil {
		return op, err
	}
	idx := indexOf(*els, op.ID)
	switch op.Kind {
	case OpMerge, OpSet:
		if idx < 0 {
			return op, fmt.Errorf("%w: element %q", ErrNotFound, op.ID)
		}
		val, parts, err := decodeOpValue(op)
		if err != nil {
			return op, err
		}
		h, err := touchedHash((*els)[idx].Body, parts, val, op.Kind)
		if err != nil {
			return op, err
		}
		op.Expect = h
	case OpRemove:
		if idx < 0 {
			return op, fmt.Errorf("%w: element %q", ErrNotFound, op.ID)
		}
		op.Expect = HashValue((*els)[idx].Body, true)
	case OpMove:
		if idx < 0 {
			return op, fmt.Errorf("%w: element %q", ErrNotFound, op.ID)
		}
		prev := ""
		if idx > 0 {
			prev = (*els)[idx-1].ID
		}
		op.ExpectPrev = &prev
	}
	return op, nil
}

func applyOp(d *Doc, op Op) error {
	els, err := d.collection(op.Collection)
	if err != nil {
		return err
	}
	idx := indexOf(*els, op.ID)

	switch op.Kind {
	case OpMerge, OpSet:
		if idx < 0 {
			return fmt.Errorf("%w: element %q", ErrNotFound, op.ID)
		}
		val, parts, err := decodeOpValue(op)
		if err != nil {
			return err
		}
		if err := checkForbidden(op.Collection, op.Kind, parts, val); err != nil {
			return err
		}
		body := (*els)[idx].Body
		got, err := touchedHash(body, parts, val, op.Kind)
		if err != nil {
			return err
		}
		if op.Expect == "" || got != op.Expect {
			return fmt.Errorf("%w: base value changed since the override was authored (expect %s, have %s)", ErrConflict, op.Expect, got)
		}
		if op.Kind == OpSet {
			return assign(body, parts, val)
		}
		obj, ok := val.(map[string]any)
		if !ok {
			return fmt.Errorf("%w: merge value must be an object", ErrInvalid)
		}
		dst := body
		if len(parts) > 0 {
			cur, found, err := lookup(body, parts)
			if err != nil {
				return err
			}
			m, isObj := cur.(map[string]any)
			switch {
			case !found:
				m = map[string]any{}
				if err := assign(body, parts, m); err != nil {
					return err
				}
			case !isObj:
				return fmt.Errorf("%w: merge target %s is not an object", ErrInvalid, op.Path)
			}
			dst = m
		}
		mergeInto(dst, obj)
		return nil

	case OpAdd:
		if idx >= 0 {
			return fmt.Errorf("%w: element id %q already exists", ErrDuplicate, op.ID)
		}
		if op.ID == "" || op.Path != "" {
			return fmt.Errorf("%w: add needs an id and no path", ErrInvalid)
		}
		val, _, err := decodeOpValue(op)
		if err != nil {
			return err
		}
		body, ok := val.(map[string]any)
		if !ok {
			return fmt.Errorf("%w: added element must be an object", ErrInvalid)
		}
		if err := checkForbidden(op.Collection, OpAdd, nil, body); err != nil {
			return err
		}
		if op.Collection == Inbounds {
			return fmt.Errorf("%w: inbounds are created through the spec, not overrides", ErrForbidden)
		}
		pos, err := insertPos(*els, op.After)
		if err != nil {
			return err
		}
		*els = insertAt(*els, pos, Element{ID: op.ID, Body: body, Meta: map[string]string{"origin": "override"}})
		return nil

	case OpRemove:
		if idx < 0 {
			return fmt.Errorf("%w: element %q", ErrNotFound, op.ID)
		}
		if op.Collection == Inbounds {
			return fmt.Errorf("%w: inbounds are removed through the spec, not overrides", ErrForbidden)
		}
		if got := HashValue((*els)[idx].Body, true); op.Expect == "" || got != op.Expect {
			return fmt.Errorf("%w: element changed since removal was authored", ErrConflict)
		}
		*els = append((*els)[:idx], (*els)[idx+1:]...)
		return nil

	case OpMove:
		if idx < 0 {
			return fmt.Errorf("%w: element %q", ErrNotFound, op.ID)
		}
		if op.ExpectPrev == nil {
			return fmt.Errorf("%w: move needs expect_prev", ErrConflict)
		}
		prev := ""
		if idx > 0 {
			prev = (*els)[idx-1].ID
		}
		if prev != *op.ExpectPrev {
			return fmt.Errorf("%w: neighbours changed (expected after %q, now after %q)", ErrConflict, *op.ExpectPrev, prev)
		}
		if op.After != nil && *op.After == op.ID {
			return fmt.Errorf("%w: cannot move an element after itself", ErrInvalid)
		}
		el := (*els)[idx]
		rest := append(append([]Element(nil), (*els)[:idx]...), (*els)[idx+1:]...)
		pos, err := insertPos(rest, op.After)
		if err != nil {
			return err
		}
		*els = insertAt(rest, pos, el)
		return nil
	}
	return fmt.Errorf("%w: unknown op %q", ErrInvalid, op.Kind)
}

func decodeOpValue(op Op) (any, []string, error) {
	parts, err := parsePointer(op.Path)
	if err != nil {
		return nil, nil, err
	}
	if op.Kind == OpSet && len(parts) == 0 {
		return nil, nil, fmt.Errorf("%w: set needs a path", ErrInvalid)
	}
	if len(op.Value) == 0 {
		return nil, nil, fmt.Errorf("%w: value is required", ErrInvalid)
	}
	val, err := decodeJSON(op.Value)
	if err != nil {
		return nil, nil, fmt.Errorf("%w: value: %v", ErrInvalid, err)
	}
	return val, parts, nil
}

// touchedHash hashes the current base values at every leaf the op will write.
func touchedHash(body map[string]any, parts []string, val any, kind OpKind) (string, error) {
	var targets [][]string
	if kind == OpSet {
		targets = [][]string{parts}
	} else {
		obj, ok := val.(map[string]any)
		if !ok {
			return "", fmt.Errorf("%w: merge value must be an object", ErrInvalid)
		}
		for _, leaf := range leaves(nil, obj) {
			targets = append(targets, append(append([]string(nil), parts...), leaf...))
		}
	}
	type pair struct {
		P string `json:"p"`
		H string `json:"h"`
	}
	var pairs []pair
	for _, t := range targets {
		v, ok, err := lookup(body, t)
		if err != nil {
			return "", err
		}
		pairs = append(pairs, pair{joinPointer(t), HashValue(v, ok)})
	}
	sort.Slice(pairs, func(a, b int) bool { return pairs[a].P < pairs[b].P })
	return HashValue(pairs, true), nil
}

// checkForbidden rejects ops that write a managed path, replace one of its
// ancestors, or carry forbidden keys or secret references in their value.
// For OpAdd, path rules do not apply (a new element gets its own tag), only
// the value scan does.
func checkForbidden(c Collection, kind OpKind, parts []string, val any) error {
	if kind != OpAdd {
		var written [][]string
		if kind == OpSet {
			written = [][]string{parts}
		} else {
			for _, leaf := range leaves(nil, val) {
				written = append(written, append(append([]string(nil), parts...), leaf...))
			}
		}
		for _, w := range written {
			wp := joinPointer(w)
			for _, f := range forbiddenPaths[c] {
				if wp == f || strings.HasPrefix(wp, f+"/") || strings.HasPrefix(f, wp+"/") {
					return fmt.Errorf("%w: %s is managed by Mimas and cannot be overridden", ErrForbidden, f)
				}
			}
		}
	}
	var walk func(v any) error
	walk = func(v any) error {
		switch t := v.(type) {
		case map[string]any:
			for k, x := range t {
				if forbiddenKeys[k] {
					return fmt.Errorf("%w: key %q may not appear in overrides", ErrForbidden, k)
				}
				if err := walk(x); err != nil {
					return err
				}
			}
		case []any:
			for _, x := range t {
				if err := walk(x); err != nil {
					return err
				}
			}
		case string:
			if strings.HasPrefix(t, SecretRefPrefix) {
				return fmt.Errorf("%w: overrides may not reference secrets", ErrForbidden)
			}
		}
		return nil
	}
	return walk(val)
}

// mergeInto deep-merges src into dst: objects merge, everything else replaces.
func mergeInto(dst, src map[string]any) {
	for k, v := range src {
		if sm, ok := v.(map[string]any); ok {
			if dm, ok := dst[k].(map[string]any); ok {
				mergeInto(dm, sm)
				continue
			}
		}
		dst[k] = deepCopy(v)
	}
}

func insertPos(els []Element, after *string) (int, error) {
	if after == nil {
		return len(els), nil
	}
	if *after == "" {
		return 0, nil
	}
	i := indexOf(els, *after)
	if i < 0 {
		return 0, fmt.Errorf("%w: neighbour %q", ErrNotFound, *after)
	}
	return i + 1, nil
}

func insertAt(els []Element, pos int, e Element) []Element {
	els = append(els, Element{})
	copy(els[pos+1:], els[pos:])
	els[pos] = e
	return els
}
