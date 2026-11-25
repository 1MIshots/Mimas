package compiler

import (
	"fmt"
	"regexp"
	"sort"
	"strings"
)

// AccessEntry grants one user access through one inbound on this engine
// instance. Credential is the per user × node secret (MIM-SEC-005).
type AccessEntry struct {
	UserID     string `json:"user_id"`
	InboundID  string `json:"inbound_id"`
	Credential string `json:"credential"`
}

// AccessState is independent of the Config Revision (§4.2). It has its own
// monotonic version and never changes the structural checksum.
type AccessState struct {
	Version uint64        `json:"version"`
	Entries []AccessEntry `json:"entries"`
}

// SecretResolver turns a secret:// reference into its value at materialization.
type SecretResolver interface {
	Resolve(ref string) (string, error)
}

// MapSecrets is a test/CLI resolver backed by a map.
type MapSecrets map[string]string

func (m MapSecrets) Resolve(ref string) (string, error) {
	v, ok := m[ref]
	if !ok {
		return "", fmt.Errorf("%w: secret %q", ErrNotFound, ref)
	}
	return v, nil
}

// Result holds both renderings. Structural contains secret references and no
// user access; Runtime is what the engine actually loads.
type Result struct {
	Structural         []byte
	StructuralChecksum string
	Runtime            []byte
	RuntimeChecksum    string
	Rebased            bool // overrides were authored against an older spec revision
}

// Build compiles a validated spec into the structural engine document.
func Build(s *Spec) (*Doc, error) {
	if err := s.Validate(); err != nil {
		return nil, err
	}
	logLevel := s.LogLevel
	if logLevel == "" {
		logLevel = "warning"
	}
	system := map[string]any{
		"log": map[string]any{"loglevel": logLevel},
		"api": map[string]any{
			"tag":      "api",
			"listen":   s.ControlAPI,
			"services": []any{"HandlerService", "StatsService"},
		},
		"stats": map[string]any{},
		"policy": map[string]any{
			"levels": map[string]any{"0": map[string]any{
				"statsUserUplink":   true,
				"statsUserDownlink": true,
			}},
			"system": map[string]any{
				"statsInboundUplink":   true,
				"statsInboundDownlink": true,
			},
		},
		"routing": map[string]any{"domainStrategy": "AsIs"},
	}

	d := &Doc{System: system}
	for _, in := range s.Inbounds {
		r := in.Reality
		d.Inbounds = append(d.Inbounds, Element{ID: in.ID, Meta: map[string]string{"flow": in.Flow}, Body: map[string]any{
			"tag":      in.Tag,
			"listen":   in.Listen,
			"port":     in.Port,
			"protocol": in.Protocol,
			"settings": map[string]any{"clients": []any{}, "decryption": "none"},
			"streamSettings": map[string]any{
				"network":  "tcp",
				"security": "reality",
				"realitySettings": map[string]any{
					"show":        false,
					"target":      r.Target,
					"serverNames": strs(r.ServerNames),
					"privateKey":  r.PrivateKeyRef,
					"shortIds":    strs(r.ShortIDs),
				},
			},
			"sniffing": map[string]any{"enabled": true, "destOverride": []any{"http", "tls", "quic"}},
		}})
	}
	for _, out := range s.Outbounds {
		d.Outbounds = append(d.Outbounds, Element{ID: out.ID, Body: map[string]any{
			"tag": out.Tag, "protocol": out.Protocol,
		}})
	}
	for _, r := range s.Rules {
		body := map[string]any{"type": "field", "outboundTag": r.OutboundTag}
		if len(r.InboundTags) > 0 {
			body["inboundTag"] = strs(r.InboundTags)
		}
		if len(r.Domains) > 0 {
			body["domain"] = strs(r.Domains)
		}
		if len(r.IPs) > 0 {
			body["ip"] = strs(r.IPs)
		}
		d.Rules = append(d.Rules, Element{ID: r.ID, Body: body})
	}
	return normalizeDoc(d)
}

func normalizeDoc(d *Doc) (*Doc, error) {
	sys, err := normalize(d.System)
	if err != nil {
		return nil, err
	}
	d.System = sys.(map[string]any)
	for _, els := range [][]Element{d.Inbounds, d.Outbounds, d.Rules} {
		for i := range els {
			b, err := normalize(els[i].Body)
			if err != nil {
				return nil, err
			}
			els[i].Body = b.(map[string]any)
		}
	}
	return d, nil
}

func strs(in []string) []any {
	out := make([]any, len(in))
	for i, s := range in {
		out[i] = s
	}
	return out
}

// Compile builds the structural document, applies overrides, renders the
// structural JSON, then materializes access and secrets into the runtime JSON.
// Rolling back a structural revision is done by compiling the older spec with
// the *current* access state — access is never rolled back with structure.
func Compile(s *Spec, ov *OverrideSet, access *AccessState, sec SecretResolver) (*Result, error) {
	doc, err := Build(s)
	if err != nil {
		return nil, err
	}
	res := &Result{}
	if ov != nil {
		res.Rebased = ov.BaseRevision != s.Revision
		if err := ov.Apply(doc); err != nil {
			return nil, err
		}
	}
	if err := validateDoc(doc); err != nil {
		return nil, err
	}
	if res.Structural, err = doc.EngineJSON(); err != nil {
		return nil, err
	}
	res.StructuralChecksum = Checksum(res.Structural)

	rt, err := Materialize(doc, access, sec)
	if err != nil {
		return nil, err
	}
	if res.Runtime, err = rt.EngineJSON(); err != nil {
		return nil, err
	}
	res.RuntimeChecksum = Checksum(res.Runtime)
	return res, nil
}

var uuidRE = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)

// Materialize returns a copy of the structural document with access entries
// inserted as clients and secret references resolved.
func Materialize(structural *Doc, access *AccessState, sec SecretResolver) (*Doc, error) {
	d := structural.Clone()
	if access != nil {
		byInbound := map[string][]AccessEntry{}
		seen := map[string]bool{}
		for _, e := range access.Entries {
			if indexOf(d.Inbounds, e.InboundID) < 0 {
				return nil, fmt.Errorf("%w: access for user %q references unknown inbound %q", ErrNotFound, e.UserID, e.InboundID)
			}
			if !uuidRE.MatchString(e.Credential) {
				return nil, fmt.Errorf("%w: credential for user %q is not a lowercase UUID", ErrInvalid, e.UserID)
			}
			key := e.InboundID + "\x00" + e.UserID
			if seen[key] {
				return nil, fmt.Errorf("%w: user %q appears twice on inbound %q", ErrDuplicate, e.UserID, e.InboundID)
			}
			seen[key] = true
			byInbound[e.InboundID] = append(byInbound[e.InboundID], e)
		}
		for i, in := range d.Inbounds {
			entries := byInbound[in.ID]
			sort.Slice(entries, func(a, b int) bool { return entries[a].UserID < entries[b].UserID })
			flow := in.Meta["flow"]
			clients := make([]any, 0, len(entries))
			for _, e := range entries {
				c := map[string]any{"id": e.Credential, "email": e.UserID, "level": 0}
				if flow != "" {
					c["flow"] = flow
				}
				clients = append(clients, c)
			}
			settings := d.Inbounds[i].Body["settings"].(map[string]any)
			settings["clients"] = clients
		}
	}
	for _, in := range d.Inbounds {
		rs, _, _ := lookup(in.Body, []string{"streamSettings", "realitySettings"})
		m, ok := rs.(map[string]any)
		if !ok {
			continue
		}
		ref, _ := m["privateKey"].(string)
		if !strings.HasPrefix(ref, SecretRefPrefix) {
			return nil, fmt.Errorf("%w: inbound %q privateKey is not a secret reference", ErrInvalid, in.ID)
		}
		val, err := sec.Resolve(ref)
		if err != nil {
			return nil, err
		}
		m["privateKey"] = val
	}
	return normalizeDoc(d)
}

// validateDoc re-checks invariants after overrides: unique IDs and tags, rule
// targets exist, no duplicated listen addresses.
func validateDoc(d *Doc) error {
	ids := map[string]bool{}
	for _, els := range [][]Element{d.Inbounds, d.Outbounds, d.Rules} {
		for _, e := range els {
			if e.ID == "" || ids[e.ID] {
				return fmt.Errorf("%w: element id %q empty or duplicated", ErrDuplicate, e.ID)
			}
			ids[e.ID] = true
		}
	}
	tags := func(els []Element, kind string) (map[string]bool, error) {
		out := map[string]bool{}
		for _, e := range els {
			t, _ := e.Body["tag"].(string)
			if t == "" || out[t] {
				return nil, fmt.Errorf("%w: %s %q has empty or duplicated tag %q", ErrDuplicate, kind, e.ID, t)
			}
			out[t] = true
		}
		return out, nil
	}
	if _, err := tags(d.Inbounds, "inbound"); err != nil {
		return err
	}
	outTags, err := tags(d.Outbounds, "outbound")
	if err != nil {
		return err
	}
	listen := map[string]string{}
	for _, e := range d.Inbounds {
		key := fmt.Sprintf("%v:%v", e.Body["listen"], e.Body["port"])
		if other, ok := listen[key]; ok {
			return fmt.Errorf("%w: inbound %q listen %s conflicts with %q", ErrConflict, e.ID, key, other)
		}
		listen[key] = e.ID
	}
	for _, r := range d.Rules {
		t, _ := r.Body["outboundTag"].(string)
		if !outTags[t] {
			return fmt.Errorf("%w: rule %q targets missing outbound %q", ErrNotFound, r.ID, t)
		}
	}
	return nil
}
