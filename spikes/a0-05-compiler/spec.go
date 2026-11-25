// Package compiler is the A0-05 feasibility spike for the Mimas Config Compiler
// (§4, §4.1, §4.2 of the spec). It compiles a minimal Mimas Spec into Xray-core
// JSON, applies addressed expert overrides by stable element ID, and keeps the
// structural configuration separate from the per-node Access State.
//
// This is spike code: it proves the model, it is not the production compiler.
package compiler

import (
	"errors"
	"fmt"
	"net"
	"sort"
	"strings"
)

// SchemaVersion of the Mimas Spec understood by this compiler.
const SchemaVersion = 1

// SecretRefPrefix marks a reference to a system secret. Structural revisions
// contain only references; values are resolved during runtime materialization.
const SecretRefPrefix = "secret://"

// Spec is the canonical, engine-independent configuration source (Mimas Spec).
// Every collection element carries a stable ID that is assigned at creation,
// survives revisions and is never sent to the engine.
type Spec struct {
	SchemaVersion int        `json:"schema_version"`
	Revision      uint64     `json:"revision"`
	LogLevel      string     `json:"log_level,omitempty"`
	ControlAPI    string     `json:"control_api"` // loopback listen address for the engine API
	Inbounds      []Inbound  `json:"inbounds"`
	Outbounds     []Outbound `json:"outbounds"`
	Rules         []Rule     `json:"routing_rules"`
}

type Inbound struct {
	ID       string   `json:"id"`
	Tag      string   `json:"tag"`
	Listen   string   `json:"listen"`
	Port     int      `json:"port"`
	Protocol string   `json:"protocol"`
	Flow     string   `json:"flow,omitempty"`
	Reality  *Reality `json:"reality,omitempty"`
}

type Reality struct {
	Target        string   `json:"target"`
	ServerNames   []string `json:"server_names"`
	PrivateKeyRef string   `json:"private_key_ref"`
	ShortIDs      []string `json:"short_ids"`
}

type Outbound struct {
	ID       string `json:"id"`
	Tag      string `json:"tag"`
	Protocol string `json:"protocol"`
}

type Rule struct {
	ID          string   `json:"id"`
	InboundTags []string `json:"inbound_tags,omitempty"`
	Domains     []string `json:"domains,omitempty"`
	IPs         []string `json:"ips,omitempty"`
	OutboundTag string   `json:"outbound_tag"`
}

var (
	supportedInbound  = map[string]bool{"vless": true}
	supportedOutbound = map[string]bool{"freedom": true, "blackhole": true}
	supportedFlow     = map[string]bool{"": true, "xtls-rprx-vision": true}
)

// Validate checks the spec before compilation. All problems are reported,
// sorted, so the message is deterministic.
func (s *Spec) Validate() error {
	var errs []string
	add := func(format string, a ...any) { errs = append(errs, fmt.Sprintf(format, a...)) }

	if s.SchemaVersion != SchemaVersion {
		add("schema_version %d is not supported (want %d)", s.SchemaVersion, SchemaVersion)
	}
	if host, _, err := net.SplitHostPort(s.ControlAPI); err != nil {
		add("control_api %q: %v", s.ControlAPI, err)
	} else if ip := net.ParseIP(host); ip == nil || !ip.IsLoopback() {
		add("control_api %q must listen on a loopback address", s.ControlAPI)
	}

	ids := map[string]string{}
	checkID := func(kind, id string) {
		switch {
		case id == "":
			add("%s: empty id", kind)
		case ids[id] != "":
			add("%s %q: id already used by %s", kind, id, ids[id])
		default:
			ids[id] = kind
		}
	}

	inTags := map[string]bool{}
	ports := map[string]string{}
	for _, in := range s.Inbounds {
		checkID("inbound", in.ID)
		if in.Tag == "" || inTags[in.Tag] {
			add("inbound %q: tag %q is empty or duplicated", in.ID, in.Tag)
		}
		inTags[in.Tag] = true
		if in.Port < 1 || in.Port > 65535 {
			add("inbound %q: port %d out of range", in.ID, in.Port)
		}
		key := fmt.Sprintf("%s:%d", in.Listen, in.Port)
		if other, ok := ports[key]; ok {
			add("inbound %q: listen %s conflicts with inbound %q", in.ID, key, other)
		}
		ports[key] = in.ID
		if !supportedInbound[in.Protocol] {
			add("inbound %q: protocol %q not supported by this compiler", in.ID, in.Protocol)
		}
		if !supportedFlow[in.Flow] {
			add("inbound %q: flow %q not supported", in.ID, in.Flow)
		}
		if in.Reality == nil {
			add("inbound %q: reality settings are required in MVP", in.ID)
			continue
		}
		r := in.Reality
		if r.Target == "" || len(r.ServerNames) == 0 || len(r.ShortIDs) == 0 {
			add("inbound %q: reality target, server_names and short_ids are required", in.ID)
		}
		if !strings.HasPrefix(r.PrivateKeyRef, SecretRefPrefix) {
			add("inbound %q: private_key_ref must be a %s reference, not a value", in.ID, SecretRefPrefix)
		}
	}

	outTags := map[string]bool{}
	for _, out := range s.Outbounds {
		checkID("outbound", out.ID)
		if out.Tag == "" || outTags[out.Tag] {
			add("outbound %q: tag %q is empty or duplicated", out.ID, out.Tag)
		}
		outTags[out.Tag] = true
		if !supportedOutbound[out.Protocol] {
			add("outbound %q: protocol %q not supported", out.ID, out.Protocol)
		}
	}
	if len(s.Outbounds) == 0 {
		add("at least one outbound is required")
	}

	for _, r := range s.Rules {
		checkID("rule", r.ID)
		if len(r.InboundTags)+len(r.Domains)+len(r.IPs) == 0 {
			add("rule %q: needs at least one matcher", r.ID)
		}
		if !outTags[r.OutboundTag] {
			add("rule %q: outbound_tag %q does not exist", r.ID, r.OutboundTag)
		}
		for _, t := range r.InboundTags {
			if !inTags[t] {
				add("rule %q: inbound tag %q does not exist", r.ID, t)
			}
		}
	}

	if len(errs) == 0 {
		return nil
	}
	sort.Strings(errs)
	return fmt.Errorf("%w: %s", ErrInvalid, strings.Join(errs, "; "))
}

// Sentinel errors. Callers match with errors.Is.
var (
	ErrInvalid   = errors.New("invalid")
	ErrConflict  = errors.New("conflict")
	ErrForbidden = errors.New("forbidden")
	ErrNotFound  = errors.New("not found")
	ErrDuplicate = errors.New("duplicate")
)
