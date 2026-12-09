package recovery_test

import (
	"errors"
	"strings"
	"testing"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/db"
	"github.com/1mishots/mimas/panel/internal/recovery"
)

func addNode(t *testing.T, owner *pgxpool.Pool, name string) string {
	t.Helper()
	var id string
	if err := owner.QueryRow(testCtx(t), `INSERT INTO mimas.nodes (name) VALUES ($1) RETURNING id::text`, name).Scan(&id); err != nil {
		t.Fatal(err)
	}
	return id
}

func record(t *testing.T, app *pgxpool.Pool, node string, epoch int64, e recovery.Evidence) error {
	t.Helper()
	return pgx.BeginFunc(testCtx(t), app, func(tx pgx.Tx) error {
		return recovery.RecordEvidence(testCtx(t), tx, node, epoch, e)
	})
}

func hash(c string) string { return strings.Repeat(c, 64) }

func evidence(command, usageEpoch, usageSeq, version int64, h string) recovery.Evidence {
	e := recovery.Evidence{CommandSeq: command, UsageCounterEpoch: usageEpoch, UsageSeq: usageSeq}
	e.AccessStates = []recovery.AccessEvidence{{Instance: "xray", Version: version, Hash: h}}
	return e
}

func report(t *testing.T, app *pgxpool.Pool) *recovery.Report {
	t.Helper()
	r, err := recovery.EvidenceReport(testCtx(t), app)
	if err != nil {
		t.Fatal(err)
	}
	return r
}

func nodeIn(t *testing.T, r *recovery.Report, id string) recovery.NodeEvidence {
	t.Helper()
	for _, n := range r.Nodes {
		if n.NodeID == id {
			return n
		}
	}
	t.Fatalf("node %s is not in the report %+v", id, r)
	return recovery.NodeEvidence{}
}

// Outside recovery mode nothing is recorded: the evidence belongs to a
// restore (ADR-0024 п. 3), and there is no report.
func TestEvidenceIsRecordedOnlyInRecoveryMode(t *testing.T) {
	owner, app := pools(t)
	node := addNode(t, owner, "eu-1")
	if err := record(t, app, node, 1, evidence(5, 1, 7, 2, hash("a"))); err != nil {
		t.Fatal(err)
	}
	var rows int
	if err := app.QueryRow(testCtx(t), `SELECT count(*) FROM mimas.node_evidence`).Scan(&rows); err != nil || rows != 0 {
		t.Fatalf("evidence outside recovery mode: %d %v", rows, err)
	}
	if r, err := recovery.EvidenceReport(testCtx(t), app); r != nil || err != nil {
		t.Fatalf("report outside recovery mode: %+v %v", r, err)
	}
}

// In recovery mode the panel keeps the highest value each node reported:
// a node that later reports less (an older disk) does not lower what is
// known. The usage counters compare as a pair: a new counter epoch starts
// its numbers from zero.
func TestEvidenceKeepsTheHighestValues(t *testing.T) {
	owner, app := pools(t)
	node := addNode(t, owner, "eu-1")
	silent := addNode(t, owner, "eu-2")
	if _, err := owner.Exec(testCtx(t), mark); err != nil {
		t.Fatal(err)
	}
	r := report(t, app)
	if r.RestoreID != "3f1d2c4b-5a69-4e7f-8a9b-0c1d2e3f4a5b" || r.PanelEpoch != 1 || r.MaxEpoch != 1 || r.Reported != 0 || r.Total != 2 {
		t.Fatalf("before any hello: %+v", r)
	}
	if err := record(t, app, node, 4, evidence(9, 2, 30, 6, hash("a"))); err != nil {
		t.Fatal(err)
	}
	// Lower values later: an older epoch, command number, version and an
	// older usage counter epoch with a larger number.
	if err := record(t, app, node, 3, evidence(8, 1, 99, 5, hash("b"))); err != nil {
		t.Fatal(err)
	}
	got := nodeIn(t, report(t, app), node)
	if got.Evidence == nil {
		t.Fatal("no evidence for the node that reported")
	}
	e := got.Evidence
	if e.ControlEpoch != 4 || e.CommandSeq != 9 || e.UsageCounterEpoch != 2 || e.UsageSeq != 30 {
		t.Fatalf("lower values replaced higher ones: %+v", e)
	}
	if len(e.AccessStates) != 1 || e.AccessStates[0].Version != 6 || e.AccessStates[0].Hash != hash("a") {
		t.Fatalf("access evidence %+v", e.AccessStates)
	}
	// Higher values replace: the same usage epoch with a higher number, a
	// newer version with its hash, and a second instance.
	more := evidence(12, 2, 31, 7, hash("c"))
	more.AccessStates = append(more.AccessStates, recovery.AccessEvidence{Instance: "xray-2", Version: 0})
	if err := record(t, app, node, 5, more); err != nil {
		t.Fatal(err)
	}
	r = report(t, app)
	e = nodeIn(t, r, node).Evidence
	if e.ControlEpoch != 5 || e.CommandSeq != 12 || e.UsageCounterEpoch != 2 || e.UsageSeq != 31 || len(e.AccessStates) != 2 ||
		e.AccessStates[0].Version != 7 || e.AccessStates[0].Hash != hash("c") || e.AccessStates[1].Instance != "xray-2" {
		t.Fatalf("higher values: %+v", e)
	}
	// The maximum epoch counts the panel's own epoch and every node's.
	if r.MaxEpoch != 5 || r.Reported != 1 || r.Total != 2 {
		t.Fatalf("report %+v", r)
	}
	if nodeIn(t, r, silent).Evidence != nil {
		t.Fatal("a silent node has evidence")
	}
	// The evidence lives in the database: a restarted panel sees it.
	again, err := db.Open(testCtx(t), app.Config().ConnString())
	if err != nil {
		t.Fatal(err)
	}
	defer again.Close()
	if r := report(t, again); r.MaxEpoch != 5 || nodeIn(t, r, node).Evidence.CommandSeq != 12 {
		t.Fatalf("after a restart: %+v", r)
	}
}

// The panel's own epoch counts too: a node behind it does not lower the
// maximum.
func TestMaxEpochIncludesThePanel(t *testing.T) {
	owner, app := pools(t)
	node := addNode(t, owner, "eu-1")
	if _, err := owner.Exec(testCtx(t), mark+`; UPDATE mimas.control_epoch SET epoch = 7`); err != nil {
		t.Fatal(err)
	}
	if err := record(t, app, node, 3, evidence(0, 0, 0, 0, "")); err != nil {
		t.Fatal(err)
	}
	if r := report(t, app); r.PanelEpoch != 7 || r.MaxEpoch != 7 {
		t.Fatalf("report %+v", r)
	}
}

// A new restore starts the evidence anew: what a node reported for another
// restore_id is neither shown nor kept as a maximum (ADR-0024 п. 7а: the
// marks of a reconciliation belong to one restore).
func TestANewRestoreStartsTheEvidenceAnew(t *testing.T) {
	owner, app := pools(t)
	node := addNode(t, owner, "eu-1")
	if _, err := owner.Exec(testCtx(t), mark); err != nil {
		t.Fatal(err)
	}
	if err := record(t, app, node, 9, evidence(50, 3, 40, 8, hash("a"))); err != nil {
		t.Fatal(err)
	}
	if _, err := owner.Exec(testCtx(t), `DELETE FROM mimas.recovery_mode; INSERT INTO mimas.recovery_mode (restore_id, backup_sha256, backup_created_at)
		VALUES ('11111111-2222-4333-8444-555555555555', repeat('cd', 32), now())`); err != nil {
		t.Fatal(err)
	}
	r := report(t, app)
	if r.Reported != 0 || r.MaxEpoch != 1 || nodeIn(t, r, node).Evidence != nil {
		t.Fatalf("evidence of another restore shown: %+v", r)
	}
	if err := record(t, app, node, 2, evidence(1, 1, 1, 1, hash("b"))); err != nil {
		t.Fatal(err)
	}
	e := nodeIn(t, report(t, app), node).Evidence
	if e == nil || e.ControlEpoch != 2 || e.CommandSeq != 1 || e.UsageSeq != 1 || e.AccessStates[0].Version != 1 {
		t.Fatalf("the old restore's values were kept: %+v", e)
	}
	var stale int
	if err := app.QueryRow(testCtx(t), `SELECT count(*) FROM mimas.node_evidence_access WHERE restore_id <> '11111111-2222-4333-8444-555555555555'`).Scan(&stale); err != nil || stale != 0 {
		t.Fatalf("access evidence of the old restore left: %d %v", stale, err)
	}
}

func TestEvidenceIsChecked(t *testing.T) {
	owner, app := pools(t)
	node := addNode(t, owner, "eu-1")
	if _, err := owner.Exec(testCtx(t), mark); err != nil {
		t.Fatal(err)
	}
	many := recovery.Evidence{}
	for i := range recovery.MaxInstances + 1 {
		many.AccessStates = append(many.AccessStates, recovery.AccessEvidence{Instance: "x" + strings.Repeat("a", i+1)})
	}
	cases := map[string]recovery.Evidence{
		"negative command":     evidence(-1, 0, 0, 0, ""),
		"negative usage":       evidence(0, 0, -1, 0, ""),
		"negative epoch":       evidence(0, -1, 0, 0, ""),
		"negative version":     evidence(0, 0, 0, -1, ""),
		"version 0 hash":       evidence(0, 0, 0, 0, hash("a")),
		"version no hash":      evidence(0, 0, 0, 1, ""),
		"upper-case hash":      evidence(0, 0, 0, 1, hash("A")),
		"bad instance":         {AccessStates: []recovery.AccessEvidence{{Instance: "Xray"}}},
		"duplicate instance":   {AccessStates: []recovery.AccessEvidence{{Instance: "xray"}, {Instance: "xray"}}},
		"too many instances":   many,
		"acked above the last": {UsageSeq: 4, UsageAcked: 5},
		"negative acked":       {UsageAcked: -1},
	}
	for name, e := range cases {
		if err := e.Validate(); !errors.Is(err, recovery.ErrEvidence) {
			t.Errorf("%s: Validate %v", name, err)
		}
		if err := record(t, app, node, 1, e); !errors.Is(err, recovery.ErrEvidence) {
			t.Errorf("%s: RecordEvidence %v", name, err)
		}
	}
	if err := record(t, app, node, 0, evidence(0, 0, 0, 0, "")); !errors.Is(err, recovery.ErrEvidence) {
		t.Errorf("epoch 0: %v", err)
	}
	if r := report(t, app); r.Reported != 0 {
		t.Fatalf("refused evidence recorded: %+v", r)
	}
}

// The schema holds the form too: a confirmed version has a hash, version 0
// has none, whoever writes.
func TestEvidenceSchema(t *testing.T) {
	owner, _ := pools(t)
	node := addNode(t, owner, "eu-1")
	if _, err := owner.Exec(testCtx(t), `INSERT INTO mimas.node_evidence (node_id, restore_id, control_epoch, command_seq, usage_counter_epoch, usage_seq)
		VALUES ($1, gen_random_uuid(), 1, 0, 0, 0)`, node); err != nil {
		t.Fatal(err)
	}
	for name, row := range map[string]string{
		"version without hash": `(1, NULL)`,
		"version 0 with hash":  `(0, repeat('a', 64))`,
		"upper-case hash":      `(1, repeat('A', 64))`,
	} {
		if _, err := owner.Exec(testCtx(t), `INSERT INTO mimas.node_evidence_access (node_id, restore_id, instance, version, hash)
			SELECT $1, gen_random_uuid(), 'xray', v, h FROM (VALUES `+row+`) AS r(v, h)`, node); err == nil {
			t.Errorf("%s accepted", name)
		}
	}
	if _, err := owner.Exec(testCtx(t), `INSERT INTO mimas.node_evidence_access (node_id, restore_id, instance, version, hash)
		VALUES ($1, gen_random_uuid(), 'xray', 1, repeat('a', 64))`, node); err != nil {
		t.Fatalf("a valid row: %v", err)
	}
}

func commandSeq(t *testing.T, app *pgxpool.Pool, node string) int64 {
	t.Helper()
	var seq int64
	if err := app.QueryRow(testCtx(t), `SELECT command_seq FROM mimas.nodes WHERE id = $1`, node).Scan(&seq); err != nil {
		t.Fatal(err)
	}
	return seq
}

// The panel's command counter of a node rises above the highest number the
// node reports (ADR-0024 п. 5, A2 step 9д-2а): a restored copy numbers its
// next commands from an older counter, and the node would take a command
// with a number it has already run as a replay and never run it. The
// counter never falls, and outside recovery mode the evidence changes
// nothing.
func TestEvidenceRaisesTheCommandCounter(t *testing.T) {
	owner, app := pools(t)
	node := addNode(t, owner, "eu-1")
	other := addNode(t, owner, "eu-2")
	if err := record(t, app, node, 1, evidence(9, 0, 0, 0, "")); err != nil {
		t.Fatal(err)
	}
	if seq := commandSeq(t, app, node); seq != 0 {
		t.Fatalf("outside recovery mode: %d", seq)
	}
	if _, err := owner.Exec(testCtx(t), mark); err != nil {
		t.Fatal(err)
	}
	if _, err := owner.Exec(testCtx(t), `UPDATE mimas.nodes SET command_seq = 4`); err != nil {
		t.Fatal(err)
	}
	if err := record(t, app, node, 1, evidence(9, 0, 0, 0, "")); err != nil {
		t.Fatal(err)
	}
	if seq := commandSeq(t, app, node); seq != 9 {
		t.Fatalf("after the evidence: %d", seq)
	}
	if seq := commandSeq(t, app, other); seq != 4 {
		t.Fatalf("another node: %d", seq)
	}
	// Less than the panel's counter lowers nothing.
	if err := record(t, app, other, 1, evidence(2, 0, 0, 0, "")); err != nil {
		t.Fatal(err)
	}
	if seq := commandSeq(t, app, other); seq != 4 {
		t.Fatalf("a lower number: %d", seq)
	}
}

// A number beyond what the counter can still count from is refused: the
// next command would overflow it.
func TestEvidenceBoundsTheCounters(t *testing.T) {
	owner, app := pools(t)
	node := addNode(t, owner, "eu-1")
	if _, err := owner.Exec(testCtx(t), mark); err != nil {
		t.Fatal(err)
	}
	for name, e := range map[string]recovery.Evidence{
		"command":       evidence(recovery.MaxCounter+1, 0, 0, 0, ""),
		"usage":         evidence(0, 0, recovery.MaxCounter+1, 0, ""),
		"counter epoch": evidence(0, recovery.MaxCounter+1, 0, 0, ""),
		"version":       evidence(0, 0, 0, recovery.MaxCounter+1, hash("a")),
	} {
		if err := record(t, app, node, 1, e); !errors.Is(err, recovery.ErrEvidence) {
			t.Errorf("%s: %v", name, err)
		}
	}
	if err := record(t, app, node, 1, evidence(recovery.MaxCounter, recovery.MaxCounter, recovery.MaxCounter, recovery.MaxCounter, hash("a"))); err != nil {
		t.Fatal(err)
	}
	if seq := commandSeq(t, app, node); seq != recovery.MaxCounter {
		t.Fatalf("at the bound: %d", seq)
	}
}
