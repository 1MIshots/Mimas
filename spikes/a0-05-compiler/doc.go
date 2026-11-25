package compiler

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"strings"
)

// Collection names the addressable arrays of the engine document. Only these
// arrays have stable element keys; every other array is opaque.
type Collection string

const (
	Inbounds  Collection = "inbounds"
	Outbounds Collection = "outbounds"
	Rules     Collection = "rules"
)

// Element is one entry of an addressable collection. ID is the stable Mimas ID;
// it is stripped when the engine JSON is rendered.
type Element struct {
	ID   string
	Body map[string]any
	Meta map[string]string // Mimas-only attributes, never rendered, not overridable
}

// Doc is the intermediate engine document: system sections that overrides may
// not touch, plus addressable collections.
type Doc struct {
	System    map[string]any // log, api, stats, policy — not overridable
	Inbounds  []Element
	Outbounds []Element
	Rules     []Element
}

func (d *Doc) collection(c Collection) (*[]Element, error) {
	switch c {
	case Inbounds:
		return &d.Inbounds, nil
	case Outbounds:
		return &d.Outbounds, nil
	case Rules:
		return &d.Rules, nil
	}
	return nil, fmt.Errorf("%w: unknown collection %q", ErrInvalid, c)
}

func indexOf(els []Element, id string) int {
	for i, e := range els {
		if e.ID == id {
			return i
		}
	}
	return -1
}

// Clone returns a deep copy.
func (d *Doc) Clone() *Doc {
	cp := func(els []Element) []Element {
		out := make([]Element, len(els))
		for i, e := range els {
			meta := make(map[string]string, len(e.Meta))
			for k, v := range e.Meta {
				meta[k] = v
			}
			out[i] = Element{ID: e.ID, Body: deepCopy(e.Body).(map[string]any), Meta: meta}
		}
		return out
	}
	return &Doc{
		System:    deepCopy(d.System).(map[string]any),
		Inbounds:  cp(d.Inbounds),
		Outbounds: cp(d.Outbounds),
		Rules:     cp(d.Rules),
	}
}

// EngineJSON renders canonical Xray JSON: sorted object keys, preserved array
// order, no HTML escaping, no Mimas IDs.
func (d *Doc) EngineJSON() ([]byte, error) {
	bodies := func(els []Element) []any {
		out := make([]any, len(els))
		for i, e := range els {
			out[i] = e.Body
		}
		return out
	}
	root := deepCopy(d.System).(map[string]any)
	root["inbounds"] = bodies(d.Inbounds)
	root["outbounds"] = bodies(d.Outbounds)
	routing, _ := root["routing"].(map[string]any)
	if routing == nil {
		routing = map[string]any{}
		root["routing"] = routing
	}
	routing["rules"] = bodies(d.Rules)
	return canonical(root)
}

func canonical(v any) ([]byte, error) {
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	enc.SetIndent("", "  ")
	if err := enc.Encode(v); err != nil {
		return nil, err
	}
	return buf.Bytes(), nil
}

// Checksum is the hex SHA-256 of rendered bytes.
func Checksum(b []byte) string {
	sum := sha256.Sum256(b)
	return hex.EncodeToString(sum[:])
}

// HashValue is a short canonical hash used by override preconditions.
// A missing value hashes to the literal "absent".
func HashValue(v any, present bool) string {
	if !present {
		return "absent"
	}
	b, err := json.Marshal(v) // map keys are sorted by encoding/json
	if err != nil {
		return "unhashable"
	}
	sum := sha256.Sum256(b)
	return hex.EncodeToString(sum[:8])
}

// normalize round-trips a value through JSON so that every number is a
// json.Number and every array is []any. This removes Go-type differences
// between compiled values and values decoded from overrides.
func normalize(v any) (any, error) {
	b, err := json.Marshal(v)
	if err != nil {
		return nil, err
	}
	return decodeJSON(b)
}

func decodeJSON(b []byte) (any, error) {
	dec := json.NewDecoder(bytes.NewReader(b))
	dec.UseNumber()
	var out any
	if err := dec.Decode(&out); err != nil {
		return nil, err
	}
	if dec.More() {
		return nil, fmt.Errorf("%w: trailing data after JSON value", ErrInvalid)
	}
	return out, nil
}

func deepCopy(v any) any {
	switch t := v.(type) {
	case map[string]any:
		out := make(map[string]any, len(t))
		for k, val := range t {
			out[k] = deepCopy(val)
		}
		return out
	case []any:
		out := make([]any, len(t))
		for i, val := range t {
			out[i] = deepCopy(val)
		}
		return out
	default:
		return v // string, bool, json.Number, nil
	}
}

// --- JSON pointer inside an element body (objects only) ---

func parsePointer(p string) ([]string, error) {
	if p == "" {
		return nil, nil
	}
	if !strings.HasPrefix(p, "/") {
		return nil, fmt.Errorf("%w: path %q must start with /", ErrInvalid, p)
	}
	parts := strings.Split(p[1:], "/")
	for i, s := range parts {
		if s == "" {
			return nil, fmt.Errorf("%w: path %q has an empty segment", ErrInvalid, p)
		}
		parts[i] = strings.ReplaceAll(strings.ReplaceAll(s, "~1", "/"), "~0", "~")
	}
	return parts, nil
}

func joinPointer(parts []string) string {
	var b strings.Builder
	for _, s := range parts {
		b.WriteByte('/')
		b.WriteString(strings.ReplaceAll(strings.ReplaceAll(s, "~", "~0"), "/", "~1"))
	}
	return b.String()
}

// lookup walks objects only. Walking into an array is refused: positional
// addressing is exactly what the override model forbids.
func lookup(body map[string]any, parts []string) (any, bool, error) {
	var cur any = body
	for i, key := range parts {
		switch node := cur.(type) {
		case map[string]any:
			v, ok := node[key]
			if !ok {
				return nil, false, nil
			}
			cur = v
		case []any:
			return nil, false, fmt.Errorf("%w: %s addresses an array by position", ErrForbidden, joinPointer(parts[:i+1]))
		default:
			return nil, false, nil
		}
	}
	return cur, true, nil
}

// assign sets body[parts] = v, creating intermediate objects.
func assign(body map[string]any, parts []string, v any) error {
	if len(parts) == 0 {
		return fmt.Errorf("%w: cannot replace a whole element with set; use remove+add", ErrInvalid)
	}
	cur := body
	for i, key := range parts[:len(parts)-1] {
		next, ok := cur[key]
		if !ok {
			m := map[string]any{}
			cur[key] = m
			cur = m
			continue
		}
		m, ok := next.(map[string]any)
		if !ok {
			return fmt.Errorf("%w: %s is not an object", ErrInvalid, joinPointer(parts[:i+1]))
		}
		cur = m
	}
	cur[parts[len(parts)-1]] = v
	return nil
}

// leaves lists the pointers of every non-object value inside v, relative to base.
// An empty object counts as a leaf.
func leaves(base []string, v any) [][]string {
	m, ok := v.(map[string]any)
	if !ok || len(m) == 0 {
		return [][]string{append([]string(nil), base...)}
	}
	var out [][]string
	for k, val := range m {
		out = append(out, leaves(append(append([]string(nil), base...), k), val)...)
	}
	return out
}
