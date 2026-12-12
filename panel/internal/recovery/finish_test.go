package recovery_test

import (
	"errors"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/accessstate"
	"github.com/1mishots/mimas/panel/internal/commands"
	"github.com/1mishots/mimas/panel/internal/leases"
	"github.com/1mishots/mimas/panel/internal/nodes"
	"github.com/1mishots/mimas/panel/internal/recovery"
)

func execSQL(t *testing.T, pool *pgxpool.Pool, sql string, args ...any) {
	t.Helper()
	if _, err := pool.Exec(testCtx(t), sql, args...); err != nil {
		t.Fatal(err)
	}
}

func phaseTwo(t *testing.T, owner, app *pgxpool.Pool) {
	t.Helper()
	execSQL(t, owner, mark)
	now := time.Now()
	if _, err := upload(t, app, sign(t, recoveryKey, advance(now)), now); err != nil {
		t.Fatal(err)
	}
}

// The application role can call the function directly. It still cannot
// skip a blocker, even with a completion from a previous restore.
func TestFinishChecksEveryRightInSQL(t *testing.T) {
	owner, app := pools(t)
	ctx := testCtx(t)
	check := func(want string) {
		t.Helper()
		var result string
		err := app.QueryRow(ctx, `SELECT mimas.recovery_finish($1)`, markRestore).Scan(&result)
		if err != nil || result != want {
			t.Fatalf("finish %s, want %s: %v", result, want, err)
		}
		if _, phase := state(t, app); phase != 2 {
			t.Fatal("mark lost")
		}
	}
	phaseTwo(t, owner, app)
	execSQL(t, owner, `INSERT INTO mimas.users(handle) VALUES ('alice');
 INSERT INTO mimas.entitlements(user_id,source,integration,external_id,version,state)
 SELECT id,'external','shop','one',1,'active' FROM mimas.users UNION ALL
 SELECT id,'external','bot','two',1,'suspended' FROM mimas.users UNION ALL
 SELECT id,'external','other','three',1,'revoked' FROM mimas.users`)
	execSQL(t, owner, `INSERT INTO mimas.reconciled_rights SELECT gen_random_uuid(),id,'admin',1,now() FROM mimas.entitlements;
 INSERT INTO mimas.reconciliation_completions(restore_id,integration) VALUES (gen_random_uuid(),'shop')`)
	check("recovery_incomplete")
	execSQL(t, owner, `INSERT INTO mimas.reconciled_rights(restore_id,entitlement_id,how,version)
 SELECT $1,id,'confirmed',1 FROM mimas.entitlements WHERE integration='shop'`, markRestore)
	check("recovery_incomplete")
	c, err := recovery.Progress(ctx, app, markRestore)
	if err != nil || c.PendingIntegrations != 1 || c.PendingRights != 1 {
		t.Fatalf("checks %+v %v", c, err)
	}
	execSQL(t, owner, `UPDATE mimas.reconciled_rights SET how='event' WHERE restore_id=$1`, markRestore)
	c, err = recovery.Progress(ctx, app, markRestore)
	if err != nil || c.PendingIntegrations != 1 {
		t.Fatalf("an applied event alone completed the bot: %+v %v", c, err)
	}
	execSQL(t, owner, `INSERT INTO mimas.reconciliation_completions(restore_id,integration) VALUES ($1,'shop'),($1,'bot')`, markRestore)
	check("recovery_incomplete") // completion alone cannot cover the suspended right
	execSQL(t, owner, `DELETE FROM mimas.reconciliation_completions WHERE integration='bot'`)
	execSQL(t, owner, `INSERT INTO mimas.reconciled_rights(restore_id,entitlement_id,how,version)
 SELECT $1,id,'admin',1 FROM mimas.entitlements WHERE integration='bot'`, markRestore)
	execSQL(t, owner, `DELETE FROM mimas.reconciliation_completions WHERE restore_id=$1 AND integration='shop'`, markRestore)
	check("recovery_incomplete") // all rights accounted for, only the bot's completion is missing
	execSQL(t, owner, `INSERT INTO mimas.reconciliation_completions(restore_id,integration) VALUES ($1,'shop')`, markRestore)
	if err := recovery.Finish(ctx, app, markRestore); err != nil {
		t.Fatal(err)
	}
}

func TestFinishSerializesAndAuditsOnce(t *testing.T) {
	owner, app := pools(t)
	ctx := testCtx(t)
	phaseTwo(t, owner, app)
	start := make(chan struct{})
	results := make(chan error, 2)
	for range 2 {
		go func() {
			<-start
			results <- recovery.Finish(ctx, app, markRestore)
		}()
	}
	close(start)
	first, second := <-results, <-results
	if first != nil {
		first, second = second, first
	}
	if first != nil || !errors.Is(second, recovery.ErrNotActive) {
		t.Fatalf("exits: %v, %v", first, second)
	}
	var n int
	if err := app.QueryRow(ctx, `SELECT count(*) FROM mimas.audit_events WHERE action='panel.recovery_finished'`).Scan(&n); err != nil || n != 1 {
		t.Fatalf("events %d: %v", n, err)
	}
}

func TestFinishChecksBeyondTheReportLimit(t *testing.T) {
	owner, app := pools(t)
	ctx := testCtx(t)
	phaseTwo(t, owner, app)
	execSQL(t, owner, `INSERT INTO mimas.nodes(name) SELECT 'node-' || i FROM generate_series(1,1024) i`)
	execSQL(t, owner, `INSERT INTO mimas.unreachable_nodes(restore_id,node_id,reason,declared_by,uncertain_rights)
		SELECT $1,id,'offline',$2,0 FROM mimas.nodes`, markRestore, declarer)
	last := addNode(t, owner, "zzz")
	execSQL(t, owner, `INSERT INTO mimas.unreachable_nodes(restore_id,node_id,reason,declared_by,uncertain_rights)
		VALUES(gen_random_uuid(),$1,'previous restore',$2,0)`, last, declarer)
	c, err := recovery.Progress(ctx, app, markRestore)
	if err != nil || c.PendingNodes != 1 {
		t.Fatalf("pending %+v %v", c, err)
	}
	if err := recovery.Finish(ctx, app, markRestore); !errors.Is(err, recovery.ErrIncomplete) {
		t.Fatalf("missed node 1025: %v", err)
	}
}

func TestFinishNeedsReconciliationAndFreshSnapshot(t *testing.T) {
	owner, app := pools(t)
	ctx := testCtx(t)
	node := addNode(t, owner, "eu-1")
	right := serve(t, owner, node, "alice", time.Now().Add(time.Hour))
	execSQL(t, owner, `UPDATE mimas.access_states SET applied_seq=seq,applied_hash=hash,applied_at=now()`)
	phaseTwo(t, owner, app)
	refuse := func() {
		t.Helper()
		if err := recovery.Finish(ctx, app, markRestore); !errors.Is(err, recovery.ErrIncomplete) {
			t.Fatalf("expected refusal, got %v", err)
		}
	}
	refuse()
	// A report at the old epoch and a hello without evidence do not suffice.
	e := evidence(9, 1, 3, 1, hash("a"))
	e.AccessStates[0].Instance = "xray-alice"
	if err := record(t, app, node, 1, e); err != nil {
		t.Fatal(err)
	}
	execSQL(t, owner, `UPDATE mimas.nodes SET control_epoch=5`)
	execSQL(t, owner, `INSERT INTO mimas.usage_progress(node_id,acked_seq) VALUES ($1,3)`, node)
	refuse()
	execSQL(t, owner, `UPDATE mimas.usage_progress SET acked_seq=2`)
	if err := record(t, app, node, 5, e); err != nil {
		t.Fatal(err)
	}
	refuse()
	e.UsageAcked = 3
	if err := record(t, app, node, 5, e); err != nil || !uncertain(t, app, right) {
		t.Fatalf("usage not reconciled: %v", err)
	}
	execSQL(t, owner, `UPDATE mimas.nodes SET command_seq=8`)
	refuse()
	execSQL(t, owner, `UPDATE mimas.nodes SET command_seq=9,control_epoch=1`)
	refuse()
	execSQL(t, owner, `UPDATE mimas.nodes SET control_epoch=5`)
	execSQL(t, owner, `UPDATE mimas.node_evidence_access SET version=4`)
	refuse()
	execSQL(t, owner, `UPDATE mimas.node_evidence_access SET version=1`)
	// No partial exit if the audit insert fails.
	execSQL(t, owner, `ALTER TABLE mimas.audit_events ADD CONSTRAINT block_finish CHECK (action <> 'panel.recovery_finished')`)
	if err := recovery.Finish(ctx, app, markRestore); err == nil {
		t.Fatal("finish without audit")
	}
	if _, phase := state(t, app); phase != 2 {
		t.Fatal("audit failure lost mark")
	}
	execSQL(t, owner, `ALTER TABLE mimas.audit_events DROP CONSTRAINT block_finish`)
	if err := recovery.Finish(ctx, app, markRestore); err != nil {
		t.Fatal(err)
	}
	assertFreshSnapshot(t, app, node, right, false)
}

func assertFreshSnapshot(t *testing.T, app *pgxpool.Pool, node, right string, late bool) {
	t.Helper()
	ctx := testCtx(t)
	access := accessstate.New(app)
	queue := commands.New(app)
	ls := leases.New(app, time.Minute)
	name := "xray-alice"
	wantSeq := int64(2)
	if late {
		wantSeq = 3 // this node already had version 2 at its first hello
	}
	issue := func(want int) {
		t.Helper()
		out, err := ls.Issue(ctx, nil, node, name, []leases.Request{{EntitlementID: right, Version: 1}})
		if err != nil && !(late && want == 0 && errors.Is(err, recovery.ErrActive)) {
			t.Fatal(err)
		}
		if len(out.Leases) != want {
			t.Fatalf("leases %+v want %d", out, want)
		}
	}
	issue(0)
	if err := access.Applied(ctx, nil, node, name, wantSeq, hash("a")); !errors.Is(err, accessstate.ErrStale) {
		t.Fatalf("ACK before pull: %v", err)
	}
	snap, err := access.Pull(ctx, nil, node, name, wantSeq-1, hash("a"))
	if err != nil || snap.Mode != accessstate.ModeSnapshot || snap.Seq != wantSeq || len(snap.Entries) != 1 {
		t.Fatalf("snapshot %+v: %v", snap, err)
	}
	again, err := access.Pull(ctx, nil, node, name, wantSeq, snap.Hash)
	if err != nil || again.Mode != accessstate.ModeSnapshot {
		t.Fatalf("unacknowledged pull %+v: %v", again, err)
	}
	if err := access.Applied(ctx, nil, node, name, snap.Seq, hash("b")); !errors.Is(err, accessstate.ErrHashMismatch) {
		t.Fatalf("wrong hash: %v", err)
	}
	issue(0)
	if late {
		if _, err := queue.Deliver(ctx, nil, node, nil); !errors.Is(err, recovery.ErrActive) {
			t.Fatalf("commands before ACK: %v", err)
		}
	}
	if err := access.Applied(ctx, nil, node, name, snap.Seq, snap.Hash); err != nil {
		t.Fatal(err)
	}
	issue(1)
	if err := queue.SetKinds(ctx, node, []string{commands.KindPing}); err != nil {
		t.Fatal(err)
	}
	cmd, err := queue.Enqueue(ctx, node, commands.KindPing, []byte("{}"), time.Minute)
	if err != nil || cmd.Seq != 10 {
		t.Fatalf("next command %+v %v", cmd, err)
	}
}

func TestFinishIsolatesTheReturningNode(t *testing.T) {
	owner, app := pools(t)
	ctx := testCtx(t)
	node := addNode(t, owner, "missing")
	right := serve(t, owner, node, "alice", time.Now().Add(time.Hour))
	phaseTwo(t, owner, app)
	if _, err := declare(t, app, node, "offline"); err != nil {
		t.Fatal(err)
	}
	if err := recovery.Finish(ctx, app, markRestore); err != nil {
		t.Fatal(err)
	}
	store := nodes.New(app, nil)
	if signed, err := store.PendingAdvance(ctx, node); err != nil || signed == "" {
		t.Fatalf("no advance after exit: %v", err)
	}
	other := addNode(t, owner, "new")
	if signed, err := store.PendingAdvance(ctx, other); err != nil || signed != "" {
		t.Fatalf("unrelated advance: %v", err)
	}
	queue := commands.New(app)
	if _, err := queue.Enqueue(ctx, node, commands.KindPing, []byte("{}"), time.Minute); !errors.Is(err, recovery.ErrActive) {
		t.Fatalf("isolated enqueue: %v", err)
	}
	execSQL(t, owner, `UPDATE mimas.nodes SET control_epoch=5 WHERE id=$1`, node)
	blocked := func() {
		t.Helper()
		if _, err := accessstate.New(app).Pull(ctx, nil, node, "xray-alice", 0, ""); !errors.Is(err, recovery.ErrActive) {
			t.Fatalf("isolated pull: %v", err)
		}
	}
	blocked()
	e := evidence(9, 1, 1, 2, hash("a"))
	e.AccessStates[0].Instance = "xray-alice"
	if err := record(t, app, node, 5, e); err != nil {
		t.Fatal(err)
	}
	blocked()
	e.UsageAcked = 1
	if err := record(t, app, node, 5, e); err != nil {
		t.Fatal(err)
	}
	assertFreshSnapshot(t, app, node, right, true)
	if signed, err := store.PendingAdvance(ctx, node); err != nil || signed != "" {
		t.Fatalf("advance after ACK: %v", err)
	}
}
