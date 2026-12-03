package usage

import (
	"encoding/json"
	"path/filepath"
	"testing"

	"github.com/1mishots/mimas/agent/accounting"
)

// Real SQLite -> wire JSON -> real PostgreSQL ledger. The transport is
// intentionally absent; dropping its ACK is modeled by not acknowledging.
func TestDurableAgentOutboxAgainstThePostgresLedger(t *testing.T) {
	ledger, pool := fixture(t)
	r := rights(t, pool, "durable-agent")[0]
	n := node(t, pool, "durable-node")
	dir := filepath.Join(t.TempDir(), "accounting")
	id := accounting.Identity{NodeID: n, Epoch: 1}
	agent, err := accounting.Create(testCtx(t), dir, id, 8)
	if err != nil {
		t.Fatal(err)
	}
	run, err := agent.StartRun(testCtx(t), []string{r})
	if err != nil {
		t.Fatal(err)
	}
	if err = agent.Record(testCtx(t), run, map[string]accounting.Counters{r: {Up: 10, Down: 20}}); err != nil {
		t.Fatal(err)
	}
	ingest := func() (*accounting.Delivery, int64) {
		t.Helper()
		delivery, err := agent.Pending(testCtx(t), 128)
		if err != nil {
			t.Fatal(err)
		}
		data, err := json.Marshal(delivery)
		if err != nil {
			t.Fatal(err)
		}
		var wire struct {
			Batches []Batch `json:"batches"`
		}
		if err = json.Unmarshal(data, &wire); err != nil {
			t.Fatal(err)
		}
		ack, err := ledger.Ingest(testCtx(t), nil, n, wire.Batches)
		if err != nil {
			t.Fatal(err)
		}
		return delivery, ack
	}
	_, ack := ingest()
	if ack != 1 {
		t.Fatal(ack)
	}
	// The panel committed but the agent never received its ACK, then died.
	agent.Close()
	agent, err = accounting.Open(testCtx(t), dir, id)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { agent.Close() }()
	d, ack := ingest()
	if ack != 1 {
		t.Fatal(ack)
	}
	if err = agent.Acknowledge(testCtx(t), d, ack); err != nil {
		t.Fatal(err)
	}
	if u := usageOf(t, ledger, r); u != (Usage{Up: 10, Down: 20}) {
		t.Fatal("lost ACK doubled usage", u)
	}
	if err = agent.Record(testCtx(t), run, map[string]accounting.Counters{r: {Up: 13, Down: 25}}); err != nil {
		t.Fatal(err)
	}
	d, ack = ingest()
	if err = agent.Acknowledge(testCtx(t), d, ack); err != nil {
		t.Fatal(err)
	}
	if _, err = agent.StartRun(testCtx(t), []string{r}); err != nil {
		t.Fatal(err)
	}
	v, err := agent.Status(testCtx(t))
	if err != nil {
		t.Fatal(err)
	}
	if err = agent.Record(testCtx(t), v.Run, map[string]accounting.Counters{r: {Up: 2, Down: 3}}); err != nil {
		t.Fatal(err)
	}
	d, ack = ingest()
	if err = agent.Acknowledge(testCtx(t), d, ack); err != nil {
		t.Fatal(err)
	}
	if u := usageOf(t, ledger, r); u != (Usage{Up: 15, Down: 28, Uncertain: true}) {
		t.Fatal("counter epoch chain", u)
	}
	report, err := ledger.Report(testCtx(t), r)
	if err != nil {
		t.Fatal(err)
	}
	if report.State != StateUncertain {
		t.Fatal(report)
	}
}
