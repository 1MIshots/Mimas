package compiler

import (
	"bytes"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

var update = flag.Bool("update", false, "rewrite golden files")

func loadJSON(t testing.TB, path string, v any) {
	t.Helper()
	b, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(b, v); err != nil {
		t.Fatalf("%s: %v", path, err)
	}
}

func fixture(t testing.TB) (*Spec, *AccessState, MapSecrets) {
	t.Helper()
	var s Spec
	var a AccessState
	sec := MapSecrets{}
	loadJSON(t, "testdata/basic/spec.json", &s)
	loadJSON(t, "testdata/basic/access.json", &a)
	loadJSON(t, "testdata/basic/secrets.json", &sec)
	return &s, &a, sec
}

func ptr(s string) *string { return &s }

func raw(t testing.TB, v any) json.RawMessage {
	t.Helper()
	b, err := json.Marshal(v)
	if err != nil {
		t.Fatal(err)
	}
	return b
}

// expertOverrides is what an operator would save in the expert editor on top
// of spec revision 7: tune sniffing, add an extra outbound, add a rule and
// move it to the top.
func expertOverrides(t testing.TB, s *Spec) *OverrideSet {
	t.Helper()
	base, err := Build(s)
	if err != nil {
		t.Fatal(err)
	}
	work := base.Clone()
	raws := []Op{
		{Kind: OpMerge, Collection: Inbounds, ID: "ib_8k2m4q", Path: "/sniffing",
			Value: raw(t, map[string]any{"routeOnly": true})},
		{Kind: OpMerge, Collection: Inbounds, ID: "ib_8k2m4q", Path: "/streamSettings/sockopt",
			Value: raw(t, map[string]any{"tcpFastOpen": true})},
		{Kind: OpAdd, Collection: Outbounds, ID: "ob_ipv4onl", After: ptr("ob_direct1"),
			Value: raw(t, map[string]any{"tag": "direct-v4", "protocol": "freedom",
				"settings": map[string]any{"domainStrategy": "UseIPv4"}})},
		{Kind: OpAdd, Collection: Rules, ID: "rl_v4only1",
			Value: raw(t, map[string]any{"type": "field", "domain": []any{"domain:example.org"}, "outboundTag": "direct-v4"})},
		{Kind: OpMove, Collection: Rules, ID: "rl_v4only1", After: ptr("")},
	}
	set := &OverrideSet{Version: 1, BaseRevision: s.Revision}
	for _, op := range raws {
		authored, err := Author(work, op)
		if err != nil {
			t.Fatalf("author %s %s: %v", op.Kind, op.ID, err)
		}
		if err := applyOp(work, authored); err != nil {
			t.Fatalf("apply %s %s: %v", op.Kind, op.ID, err)
		}
		set.Ops = append(set.Ops, authored)
	}
	return set
}

func compileFixture(t testing.TB) (*Result, *Spec, *OverrideSet, *AccessState, MapSecrets) {
	t.Helper()
	s, a, sec := fixture(t)
	ov := expertOverrides(t, s)
	res, err := Compile(s, ov, a, sec)
	if err != nil {
		t.Fatal(err)
	}
	return res, s, ov, a, sec
}

func checkGolden(t *testing.T, name string, got []byte) {
	t.Helper()
	path := filepath.Join("testdata", "basic", name)
	if *update {
		if err := os.WriteFile(path, got, 0o644); err != nil {
			t.Fatal(err)
		}
		return
	}
	want, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("%v (run go test -update to create)", err)
	}
	if !bytes.Equal(got, want) {
		t.Errorf("%s differs from golden file; run go test -update and review the diff", name)
	}
}

func TestGolden(t *testing.T) {
	res, _, ov, _, _ := compileFixture(t)
	ovJSON, err := canonical(ov)
	if err != nil {
		t.Fatal(err)
	}
	checkGolden(t, "overrides.golden.json", ovJSON)
	checkGolden(t, "structural.golden.json", res.Structural)
	checkGolden(t, "runtime.golden.json", res.Runtime)
}

// MIM-CFG-001: identical normalized input gives identical bytes and checksum.
func TestDeterministic(t *testing.T) {
	first, s, ov, a, sec := compileFixture(t)
	for i := 0; i < 50; i++ {
		// Re-order access entries: input order must not matter.
		shuffled := &AccessState{Version: a.Version}
		for j := len(a.Entries) - 1; j >= 0; j-- {
			shuffled.Entries = append(shuffled.Entries, a.Entries[j])
		}
		res, err := Compile(s, ov, shuffled, sec)
		if err != nil {
			t.Fatal(err)
		}
		if res.StructuralChecksum != first.StructuralChecksum || res.RuntimeChecksum != first.RuntimeChecksum {
			t.Fatalf("run %d: checksum changed", i)
		}
	}
}

// MIM-CFG-004: 100 user creations do not change the structural revision.
func TestAccessDoesNotChangeStructure(t *testing.T) {
	s, _, sec := fixture(t)
	empty, err := Compile(s, nil, &AccessState{}, sec)
	if err != nil {
		t.Fatal(err)
	}
	access := &AccessState{}
	runtimes := map[string]bool{empty.RuntimeChecksum: true}
	for i := 0; i < 100; i++ {
		access.Version++
		access.Entries = append(access.Entries, AccessEntry{
			UserID:     fmt.Sprintf("u_%03d", i),
			InboundID:  "ib_8k2m4q",
			Credential: fmt.Sprintf("00000000-0000-4000-8000-%012d", i),
		})
		res, err := Compile(s, nil, access, sec)
		if err != nil {
			t.Fatal(err)
		}
		if res.StructuralChecksum != empty.StructuralChecksum {
			t.Fatalf("user %d changed the structural checksum", i)
		}
		if runtimes[res.RuntimeChecksum] {
			t.Fatalf("user %d did not change the runtime checksum", i)
		}
		runtimes[res.RuntimeChecksum] = true
	}
}

// Secrets never appear in the structural rendering; users never appear in it.
func TestStructuralHasNoSecretsOrUsers(t *testing.T) {
	res, _, _, a, sec := compileFixture(t)
	for _, v := range sec {
		if bytes.Contains(res.Structural, []byte(v)) {
			t.Fatal("secret value leaked into structural JSON")
		}
		if !bytes.Contains(res.Runtime, []byte(v)) {
			t.Fatal("secret value missing from runtime JSON")
		}
	}
	for _, e := range a.Entries {
		if bytes.Contains(res.Structural, []byte(e.Credential)) {
			t.Fatal("user credential leaked into structural JSON")
		}
	}
	if bytes.Contains(res.Runtime, []byte("ib_8k2m4q")) || bytes.Contains(res.Runtime, []byte("rl_private")) {
		t.Fatal("Mimas IDs must not be sent to the engine")
	}
}

// MIM-CFG-005: a change to another field or element of the base survives.
func TestOverrideSurvivesUnrelatedBaseChange(t *testing.T) {
	s, a, sec := fixture(t)
	ov := expertOverrides(t, s)

	s2 := *s
	s2.Revision = 8
	s2.Inbounds = append([]Inbound(nil), s.Inbounds...)
	s2.Inbounds[0].Port = 8443 // other field, same element
	s2.Rules = append([]Rule(nil), s.Rules...)
	s2.Rules[1].Domains = []string{"geosite:category-public-tracker", "domain:tracker.test"} // other element

	res, err := Compile(&s2, ov, a, sec)
	if err != nil {
		t.Fatalf("unrelated base change must not conflict: %v", err)
	}
	if !res.Rebased {
		t.Error("expected Rebased=true when base revision moved")
	}
	for _, want := range []string{`"routeOnly": true`, `"tcpFastOpen": true`, `"port": 8443`, `"domain:tracker.test"`, `"direct-v4"`} {
		if !bytes.Contains(res.Runtime, []byte(want)) {
			t.Errorf("runtime lost %s", want)
		}
	}
}

// A base change to a field the override writes must block publication.
func TestOverrideConflictBlocks(t *testing.T) {
	s, a, sec := fixture(t)
	base, _ := Build(s)
	op, err := Author(base, Op{Kind: OpSet, Collection: Inbounds, ID: "ib_8k2m4q",
		Path: "/streamSettings/realitySettings/serverNames", Value: raw(t, []any{"cdn.example.com"})})
	if err != nil {
		t.Fatal(err)
	}
	ov := &OverrideSet{Version: 1, BaseRevision: s.Revision, Ops: []Op{op}}
	if _, err := Compile(s, ov, a, sec); err != nil {
		t.Fatalf("unchanged base must apply: %v", err)
	}
	s2 := *s
	s2.Inbounds = append([]Inbound(nil), s.Inbounds...)
	r := *s.Inbounds[0].Reality
	r.ServerNames = []string{"www.example.net"}
	s2.Inbounds[0].Reality = &r
	if _, err := Compile(&s2, ov, a, sec); !errors.Is(err, ErrConflict) {
		t.Fatalf("want ErrConflict, got %v", err)
	}
}

func TestForbiddenOverrides(t *testing.T) {
	s, _, _ := fixture(t)
	base, _ := Build(s)
	cases := []Op{
		{Kind: OpSet, Collection: Inbounds, ID: "ib_8k2m4q", Path: "/settings/clients", Value: raw(t, []any{})},
		{Kind: OpSet, Collection: Inbounds, ID: "ib_8k2m4q", Path: "/settings", Value: raw(t, map[string]any{"decryption": "none"})},
		{Kind: OpMerge, Collection: Inbounds, ID: "ib_8k2m4q", Path: "/streamSettings/realitySettings", Value: raw(t, map[string]any{"privateKey": "x"})},
		{Kind: OpMerge, Collection: Inbounds, ID: "ib_8k2m4q", Path: "", Value: raw(t, map[string]any{"tag": "renamed"})},
		{Kind: OpMerge, Collection: Inbounds, ID: "ib_8k2m4q", Path: "", Value: raw(t, map[string]any{"streamSettings": "plain"})},
		{Kind: OpMerge, Collection: Outbounds, ID: "ob_direct1", Path: "/settings", Value: raw(t, map[string]any{"password": "x"})},
		{Kind: OpMerge, Collection: Outbounds, ID: "ob_direct1", Path: "/settings", Value: raw(t, map[string]any{"k": "secret://engine-private/reality-main@v1"})},
		{Kind: OpAdd, Collection: Outbounds, ID: "ob_new0001", Value: raw(t, map[string]any{"tag": "x", "protocol": "vless", "settings": map[string]any{"clients": []any{}}})},
		{Kind: OpAdd, Collection: Inbounds, ID: "ib_new0001", Value: raw(t, map[string]any{"tag": "x"})},
		{Kind: OpRemove, Collection: Inbounds, ID: "ib_8k2m4q"},
		{Kind: OpSet, Collection: Inbounds, ID: "ib_8k2m4q", Path: "/sniffing/destOverride/0", Value: raw(t, "http")},
	}
	for i, c := range cases {
		op, err := Author(base, c)
		if err == nil {
			err = applyOp(base.Clone(), op)
		}
		if !errors.Is(err, ErrForbidden) {
			t.Errorf("case %d (%s %s): want ErrForbidden, got %v", i, c.Kind, c.Path, err)
		}
	}
}

func TestDuplicateAndMissing(t *testing.T) {
	s, _, _ := fixture(t)
	base, _ := Build(s)
	dup := Op{Kind: OpAdd, Collection: Outbounds, ID: "ob_direct1", Value: raw(t, map[string]any{"tag": "x", "protocol": "freedom"})}
	if err := applyOp(base.Clone(), dup); !errors.Is(err, ErrDuplicate) {
		t.Errorf("duplicate id: want ErrDuplicate, got %v", err)
	}
	dupTag := &OverrideSet{Ops: []Op{{Kind: OpAdd, Collection: Outbounds, ID: "ob_x000001", Value: raw(t, map[string]any{"tag": "direct", "protocol": "freedom"})}}}
	d := base.Clone()
	if err := dupTag.Apply(d); err == nil {
		if err := validateDoc(d); !errors.Is(err, ErrDuplicate) {
			t.Errorf("duplicate tag: want ErrDuplicate, got %v", err)
		}
	}
	missing := Op{Kind: OpMerge, Collection: Rules, ID: "rl_gone000", Expect: "x", Value: raw(t, map[string]any{"a": 1})}
	if err := applyOp(base.Clone(), missing); !errors.Is(err, ErrNotFound) {
		t.Errorf("missing id: want ErrNotFound, got %v", err)
	}
	noExpect := Op{Kind: OpMerge, Collection: Rules, ID: "rl_private", Value: raw(t, map[string]any{"a": 1})}
	if err := applyOp(base.Clone(), noExpect); !errors.Is(err, ErrConflict) {
		t.Errorf("missing precondition: want ErrConflict, got %v", err)
	}
}

func TestMoveChecksNeighbours(t *testing.T) {
	s, a, sec := fixture(t)
	base, _ := Build(s)
	mv, err := Author(base, Op{Kind: OpMove, Collection: Rules, ID: "rl_bittorr", After: ptr("")})
	if err != nil {
		t.Fatal(err)
	}
	ov := &OverrideSet{BaseRevision: s.Revision, Ops: []Op{mv}}
	res, err := Compile(s, ov, a, sec)
	if err != nil {
		t.Fatal(err)
	}
	if i, j := bytes.Index(res.Runtime, []byte("category-public-tracker")), bytes.Index(res.Runtime, []byte("geoip:private")); i > j {
		t.Fatal("rule was not moved to the top")
	}
	// A new rule inserted by the spec between the two changes the neighbours.
	s2 := *s
	s2.Rules = []Rule{s.Rules[0], {ID: "rl_inserted", IPs: []string{"10.0.0.0/8"}, OutboundTag: "direct"}, s.Rules[1]}
	if _, err := Compile(&s2, ov, a, sec); !errors.Is(err, ErrConflict) {
		t.Fatalf("want ErrConflict after neighbours changed, got %v", err)
	}
}

// MIM-CFG-003: form → expert → form does not lose expert fields. The form edits
// the spec; expert fields live in the override layer and are re-applied.
func TestFormExpertFormKeepsExpertFields(t *testing.T) {
	s, a, sec := fixture(t)
	ov := expertOverrides(t, s)
	// "form" edit: operator changes log level and the REALITY target in the simple UI.
	s2 := *s
	s2.LogLevel = "info"
	s2.Inbounds = append([]Inbound(nil), s.Inbounds...)
	r := *s.Inbounds[0].Reality
	r.Target = "www.example.net:443"
	s2.Inbounds[0].Reality = &r
	res, err := Compile(&s2, ov, a, sec)
	if err != nil {
		t.Fatal(err)
	}
	for _, want := range []string{`"routeOnly": true`, `"tcpFastOpen": true`, `"UseIPv4"`, `"www.example.net:443"`, `"loglevel": "info"`} {
		if !bytes.Contains(res.Runtime, []byte(want)) {
			t.Errorf("lost %s after form edit", want)
		}
	}
}

// Rolling back structure never rolls back access: compiling the old revision
// with the current access state keeps revoked users revoked (MIM-CFG-005, §4.2).
func TestStructuralRollbackKeepsCurrentAccess(t *testing.T) {
	s, a, sec := fixture(t)
	old := *s // revision 7 — the rollback target
	cur := *s
	cur.Revision = 8
	cur.LogLevel = "debug"

	revoked := &AccessState{Version: a.Version + 1}
	for _, e := range a.Entries {
		if e.UserID != "u_bob" {
			revoked.Entries = append(revoked.Entries, e)
		}
	}
	res, err := Compile(&old, nil, revoked, sec)
	if err != nil {
		t.Fatal(err)
	}
	if bytes.Contains(res.Runtime, []byte("u_bob")) {
		t.Fatal("rollback of structure resurrected a revoked user")
	}
	if !bytes.Contains(res.Runtime, []byte("u_alice")) {
		t.Fatal("active user missing after rollback")
	}
}

func TestOverrideApplyIsAtomic(t *testing.T) {
	s, _, _ := fixture(t)
	base, _ := Build(s)
	before, _ := base.EngineJSON()
	good, _ := Author(base, Op{Kind: OpMerge, Collection: Inbounds, ID: "ib_8k2m4q", Path: "/sniffing", Value: raw(t, map[string]any{"routeOnly": true})})
	bad := Op{Kind: OpRemove, Collection: Rules, ID: "rl_private", Expect: "wrong"}
	if err := (&OverrideSet{Ops: []Op{good, bad}}).Apply(base); !errors.Is(err, ErrConflict) {
		t.Fatalf("want ErrConflict, got %v", err)
	}
	after, _ := base.EngineJSON()
	if !bytes.Equal(before, after) {
		t.Fatal("failed override set partially modified the document")
	}
}

func TestSpecValidation(t *testing.T) {
	s, _, _ := fixture(t)
	bad := *s
	bad.ControlAPI = "0.0.0.0:10085"
	bad.Inbounds = append([]Inbound(nil), s.Inbounds...)
	r := *s.Inbounds[0].Reality
	r.PrivateKeyRef = "plain-key-value"
	bad.Inbounds[0].Reality = &r
	bad.Inbounds = append(bad.Inbounds, Inbound{ID: "ib_8k2m4q", Tag: "vless-reality", Listen: "0.0.0.0", Port: 443, Protocol: "vmess"})
	bad.Rules = append(bad.Rules, Rule{ID: "rl_nomatch", OutboundTag: "nowhere"})
	err := bad.Validate()
	if !errors.Is(err, ErrInvalid) {
		t.Fatalf("want ErrInvalid, got %v", err)
	}
	for _, want := range []string{"loopback", "secret://", "already used", "conflicts", "not supported", "needs at least one matcher", "does not exist"} {
		if !strings.Contains(err.Error(), want) {
			t.Errorf("validation message lacks %q: %v", want, err)
		}
	}
}

func TestMaterializeRejectsBadAccess(t *testing.T) {
	s, _, sec := fixture(t)
	for name, a := range map[string]*AccessState{
		"unknown inbound": {Entries: []AccessEntry{{UserID: "u", InboundID: "ib_none", Credential: "2f1c1b52-9a1e-4a8e-9c44-3f9a7c0d5b21"}}},
		"bad uuid":        {Entries: []AccessEntry{{UserID: "u", InboundID: "ib_8k2m4q", Credential: "not-a-uuid"}}},
		"duplicate":       {Entries: []AccessEntry{{UserID: "u", InboundID: "ib_8k2m4q", Credential: "2f1c1b52-9a1e-4a8e-9c44-3f9a7c0d5b21"}, {UserID: "u", InboundID: "ib_8k2m4q", Credential: "8d3e0a4b-6c2f-4e19-8b7a-1c5d9e2f4a60"}}},
	} {
		if _, err := Compile(s, nil, a, sec); err == nil {
			t.Errorf("%s: expected error", name)
		}
	}
	if _, err := Compile(s, nil, nil, MapSecrets{}); !errors.Is(err, ErrNotFound) {
		t.Errorf("missing secret: want ErrNotFound, got %v", err)
	}
}
