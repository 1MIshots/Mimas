package compiler

import (
	"bytes"
	"encoding/json"
	"testing"
)

// FuzzOverrides feeds arbitrary op lists to the override engine. Invariants:
// no panic; a successful apply never writes user access, secrets or managed
// identity; rendering is deterministic.
func FuzzOverrides(f *testing.F) {
	seeds := []string{
		`[{"op":"merge","collection":"inbounds","id":"ib_8k2m4q","path":"/sniffing","value":{"routeOnly":true},"expect":"x"}]`,
		`[{"op":"set","collection":"inbounds","id":"ib_8k2m4q","path":"/settings/clients","value":[{"id":"x"}],"expect":"absent"}]`,
		`[{"op":"add","collection":"rules","id":"rl_n","after":"","value":{"type":"field","ip":["1.1.1.1"],"outboundTag":"direct"}}]`,
		`[{"op":"move","collection":"rules","id":"rl_bittorr","after":"","expect_prev":"rl_private"}]`,
		`[{"op":"remove","collection":"outbounds","id":"ob_block01","expect":"00"}]`,
		`[{"op":"merge","collection":"inbounds","id":"ib_8k2m4q","path":"/a~1b/~0c","value":{"":{"x":[1,{"y":null}]}}}]`,
	}
	for _, s := range seeds {
		f.Add([]byte(s), true)
	}
	s, _, _ := fixture(f)
	base, err := Build(s)
	if err != nil {
		f.Fatal(err)
	}
	baseRef := s.Inbounds[0].Reality.PrivateKeyRef

	f.Fuzz(func(t *testing.T, data []byte, author bool) {
		var ops []Op
		if json.Unmarshal(data, &ops) != nil || len(ops) > 16 {
			return
		}
		d := base.Clone()
		for i := range ops {
			if author {
				if a, err := Author(d, ops[i]); err == nil {
					ops[i] = a
				}
			}
			if applyOp(d, ops[i]) != nil {
				return
			}
		}
		if validateDoc(d) != nil {
			return
		}
		for _, in := range d.Inbounds {
			clients, _, _ := lookup(in.Body, []string{"settings", "clients"})
			if c, ok := clients.([]any); !ok || len(c) != 0 {
				t.Fatalf("override wrote user access: %v", clients)
			}
			pk, _, _ := lookup(in.Body, []string{"streamSettings", "realitySettings", "privateKey"})
			if pk != baseRef {
				t.Fatalf("override changed privateKey reference: %v", pk)
			}
			if in.Body["tag"] != "vless-reality" || in.Body["protocol"] != "vless" {
				t.Fatalf("override changed inbound identity")
			}
		}
		a, err := d.EngineJSON()
		if err != nil {
			return
		}
		b, _ := d.Clone().EngineJSON()
		if !bytes.Equal(a, b) {
			t.Fatal("rendering is not deterministic")
		}
	})
}
