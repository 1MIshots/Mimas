package journal

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

func TestParseXrayStatsIsExact(t *testing.T) {
	data := []byte(`{"stat":[
		{"name":"user>>>alice>>>traffic>>>uplink","value":"9007199254740993"},
		{"name":"user>>>alice>>>traffic>>>downlink","value":12},
		{"name":"user>>>bob>>>traffic>>>uplink"},
		{"name":"user>>>bob>>>traffic>>>downlink","value":"0"}]}`)
	got, err := ParseXrayStats(data)
	want := map[string]Counters{"alice": {Up: 9007199254740993, Down: 12}, "bob": {}}
	if err != nil || !reflect.DeepEqual(got, want) {
		t.Fatalf("parse = %+v, %v", got, err)
	}
	empty, err := ParseXrayStats([]byte(`{}`))
	if err != nil || len(empty) != 0 {
		t.Fatalf("no counters yet = %+v, %v", empty, err)
	}
}

func TestParseXrayStatsRejectsAmbiguousCounters(t *testing.T) {
	for name, data := range map[string]string{
		"negative":       `{"stat":[{"name":"user>>>a>>>traffic>>>uplink","value":"-1"},{"name":"user>>>a>>>traffic>>>downlink"}]}`,
		"float":          `{"stat":[{"name":"user>>>a>>>traffic>>>uplink","value":1.5},{"name":"user>>>a>>>traffic>>>downlink"}]}`,
		"exponent":       `{"stat":[{"name":"user>>>a>>>traffic>>>uplink","value":"1e3"},{"name":"user>>>a>>>traffic>>>downlink"}]}`,
		"above int64":    `{"stat":[{"name":"user>>>a>>>traffic>>>uplink","value":"9223372036854775808"},{"name":"user>>>a>>>traffic>>>downlink"}]}`,
		"duplicate":      `{"stat":[{"name":"user>>>a>>>traffic>>>uplink"},{"name":"user>>>a>>>traffic>>>uplink"},{"name":"user>>>a>>>traffic>>>downlink"}]}`,
		"one direction":  `{"stat":[{"name":"user>>>a>>>traffic>>>uplink","value":"5"}]}`,
		"foreign name":   `{"stat":[{"name":"inbound>>>x>>>traffic>>>uplink","value":"5"}]}`,
		"empty email":    `{"stat":[{"name":"user>>>>>>traffic>>>uplink"},{"name":"user>>>>>>traffic>>>downlink"}]}`,
		"unknown field":  `{"stat":[],"extra":1}`,
		"trailing value": `{"stat":[]} {}`,
	} {
		if _, err := ParseXrayStats([]byte(data)); err == nil {
			t.Fatalf("%s accepted", name)
		}
	}
}

func TestPanelFileRoundTripRebuildsTheSameLedger(t *testing.T) {
	path := filepath.Join(t.TempDir(), "panel.json")
	if _, err := LoadPanel(path); !errors.Is(err, ErrNoState) {
		t.Fatalf("missing panel = %v", err)
	}
	p := NewPanel()
	batches := []Batch{
		{Node: "n", Instance: "i", Epoch: 1, Seq: 1, User: "a", Kind: KindUsage, Up: 5, CumUp: 5},
		{Node: "n", Instance: "i", Epoch: 1, Seq: 2, User: "a", Kind: KindLost, CumUp: 5},
	}
	if _, err := p.Ingest(batches); err != nil {
		t.Fatal(err)
	}
	if err := SavePanel(path, p); err != nil {
		t.Fatal(err)
	}
	loaded, err := LoadPanel(path)
	if err != nil || !reflect.DeepEqual(loaded.Records("n"), batches) || loaded.Totals["a"].Up != 5 || !loaded.Uncertain["a"] {
		t.Fatalf("loaded = %+v, %v", loaded, err)
	}
	if got := loaded.Cum("n", 1, "a"); got.Up != 5 {
		t.Fatalf("cumulative = %+v", got)
	}
}

func writePanelFile(t *testing.T, path string, records []byte) {
	t.Helper()
	sum := sha256.Sum256(records)
	data, err := json.Marshal(panelFile{SHA256: hex.EncodeToString(sum[:]), Records: records})
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, data, 0o600); err != nil {
		t.Fatal(err)
	}
}

func TestPanelFileChecksumCatchesConsistentLookingEdit(t *testing.T) {
	path := filepath.Join(t.TempDir(), "panel.json")
	p := NewPanel()
	if _, err := p.Ingest([]Batch{{Node: "n", Instance: "i", Epoch: 1, Seq: 1, User: "a", Kind: KindUsage, Up: 5, CumUp: 5}}); err != nil {
		t.Fatal(err)
	}
	if err := SavePanel(path, p); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	// Up and cumulative both edited: the chain still replays, only the checksum differs.
	edited := strings.ReplaceAll(string(data), `"up":5,`, `"up":6,`)
	edited = strings.ReplaceAll(edited, `"cum_up":5,`, `"cum_up":6,`)
	if edited == string(data) {
		t.Fatal("test edit did not apply")
	}
	if err := os.WriteFile(path, []byte(edited), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := LoadPanel(path); !errors.Is(err, ErrCorrupt) {
		t.Fatalf("edited panel accepted: %v", err)
	}
}

func TestPanelFileWithGapDoesNotReplay(t *testing.T) {
	path := filepath.Join(t.TempDir(), "panel.json")
	records, err := json.Marshal([]Batch{
		{Node: "n", Instance: "i", Epoch: 1, Seq: 1, User: "a", Kind: KindUsage, Up: 5, CumUp: 5},
		{Node: "n", Instance: "i", Epoch: 1, Seq: 3, User: "a", Kind: KindUsage, Up: 1, CumUp: 6},
	})
	if err != nil {
		t.Fatal(err)
	}
	writePanelFile(t, path, records)
	if _, err := LoadPanel(path); !errors.Is(err, ErrCorrupt) {
		t.Fatalf("panel with a sequence gap accepted: %v", err)
	}
}
