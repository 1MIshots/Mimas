package e2e

import (
	"context"
	"crypto/sha256"
	"crypto/x509"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"slices"

	"strings"
	"testing"
	"time"

	"filippo.io/age"
	"github.com/1mishots/mimas/panel/internal/dbtest"
	"github.com/1mishots/mimas/panel/internal/testagent"
)

const restorePath = "/api/v1/recovery-mode"
const rightsPath = "/api/v1/entitlements"

func readDrillFile(t *testing.T, name string) []byte {
	t.Helper()
	data, err := os.ReadFile(name)
	if err != nil {
		t.Fatal(err)
	}
	return data
}

func drillConfig(t *testing.T, d dbtest.Database, listen, control, public string, admin map[string]string, recipients ...string) string {
	t.Helper()
	dir := t.TempDir()
	app, owner := connectionFiles(t, dir, d)
	cfg := filepath.Join(dir, "panel.json")
	settings := map[string]any{
		"listen": listen, "database_url_file": app, "migrate_database_url_file": owner,
		"kek_file": filepath.Join(dir, "kek"), "recovery_public_key_file": public,
		"authorization_lease_ttl": "1h", "shutdown_timeout": "5s",
		"control": map[string]any{"listen": control, "ca_key_file": filepath.Join(dir, "ca.key"),
			"ca_cert_file": filepath.Join(dir, "ca.crt"), "server_names": []string{"127.0.0.1"}},
		"backup": map[string]any{"directory": dir, "recipients": recipients},
	}
	if admin != nil {
		settings["admin"] = admin
	}
	data, err := json.Marshal(settings)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(cfg, data, 0600); err != nil {
		t.Fatal(err)
	}
	return cfg
}

// The signing key and password stay with the test operator. No test-only
// signature bypass or reduced work factor in either binary.
func recoveryTool(t *testing.T, tool string, args ...string) {
	t.Helper()
	cmd := exec.Command(tool, args...)
	cmd.Stdin = strings.NewReader(strings.Repeat("temporary test key passphrase\n", 2))
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("recovery %s: %v\n%s", args[0], err, out)
	}
}

func enrollDrillNode(ctx context.Context, c client, admin, control, name string, roots *x509.CertPool) *testagent.Agent {
	c.t.Helper()
	id := c.must(201, "POST", "/api/v1/nodes", admin, map[string]string{"name": name})["id"].(string)
	token := c.must(201, "POST", "/api/v1/nodes/"+id+"/enrollment-tokens", admin, map[string]string{"expires_in": "1h"})["token"].(string)
	a, err := testagent.Enroll(ctx, control, roots, token)
	if err != nil {
		c.t.Fatal(err)
	}
	if err := a.Hello(ctx); err != nil {
		c.t.Fatal(err)
	}
	if err := a.Sync(ctx); err != nil {
		c.t.Fatal(err)
	}
	return a
}

func (c client) drillPut(token, id, event string, version int, state, outcome string) {
	c.t.Helper()
	status := 200
	if outcome == "stale" {
		status = 409
	}
	r := c.must(status, "PUT", rightsPath+"/"+id, token, map[string]any{"event_id": event, "version": version, "state": state, "user_handle": "user-" + strings.ToLower(id)})
	if e := r["event"].(map[string]any); e["outcome"] != outcome || e["replay"] != false {
		c.t.Fatalf("unexpected event: %v", e)
	}
}

func (c client) drillAccess(admin, node string) map[string]string {
	c.t.Helper()
	instances := c.must(200, "GET", "/api/v1/nodes/"+node+"/access", admin, nil)["instances"].([]any)
	ids := map[string]string{}
	for _, v := range instances[0].(map[string]any)["rights"].([]any) {
		r := v.(map[string]any)
		ids[r["external_id"].(string)] = r["entitlement_id"].(string)
	}
	return ids
}

func (c client) drillCommand(admin, node string) testagent.CommandMsg {
	c.t.Helper()
	r := c.must(201, "POST", "/api/v1/nodes/"+node+"/commands", admin,
		map[string]any{"kind": "ping", "payload": map[string]int{"n": 1}, "deadline_in": "10m"})
	deadline, err := time.Parse(time.RFC3339Nano, r["deadline"].(string))
	if err != nil {
		c.t.Fatal(err)
	}
	return testagent.CommandMsg{ID: r["id"].(string), Seq: int64(r["seq"].(float64)), Deadline: deadline}
}

func (c client) drillCursor(bot string) string {
	c.t.Helper()
	return c.must(200, "GET", rightsPath, bot, nil)["next_after"].(string)
}

func (c client) resetCursor(bot, cursor string) {
	c.t.Helper()
	if r := c.must(410, "GET", rightsPath+"?after="+url.QueryEscape(cursor), bot, nil); r["error"] != "cursor_reset" {
		c.t.Fatalf("old cursor: %v", r)
	}
}

func checkFrozen(t *testing.T, ctx context.Context, a *testagent.Agent) {
	t.Helper()
	if err := a.Sync(ctx); err == nil || !strings.Contains(err.Error(), "recovery_mode") {
		t.Fatalf("access while frozen: %v", err)
	}
	if _, err := a.RenewLeases(ctx); err == nil || !strings.Contains(err.Error(), "recovery_mode") {
		t.Fatalf("leases while frozen: %v", err)
	}
	if _, err := a.PollCommands(ctx); err == nil || err.Error() != "poll: 409" {
		t.Fatalf("commands while frozen: %v", err)
	}
}

// ADR-0024, A2 step 9и. One encrypted archive, two fresh databases with
// the original roles and two agents that outlive the panel process.
func TestRecoveryFromTheSameBackupTwice(t *testing.T) {
	for _, tool := range []string{"pg_dump", "pg_restore"} {
		if _, err := exec.LookPath(tool); err != nil {
			if os.Getenv("MIMAS_TEST_DATABASE_REQUIRED") == "1" {
				t.Fatal(err)
			}
			t.Skip("PostgreSQL 18 tools required")
		}
	}
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Minute)
	defer cancel()
	source := dbtest.Fresh(t)
	binary, tool := build(t), buildCommand(t, "mimas-recovery")
	offline := t.TempDir()
	// TempDir's child directory inherits the umask. Backup requires a
	// private output directory even on a host with umask 022.
	if err := os.Chmod(offline, 0700); err != nil {
		t.Fatal(err)
	}
	private, public := filepath.Join(offline, "recovery.key"), filepath.Join(offline, "recovery.pub")
	recoveryTool(t, tool, "keygen", "-out", private, "-public-out", public)
	identity, err := age.GenerateX25519Identity()
	if err != nil {
		t.Fatal(err)
	}
	spare, err := age.GenerateX25519Identity()
	if err != nil {
		t.Fatal(err)
	}
	identityFile := filepath.Join(offline, "identity")
	if err := os.WriteFile(identityFile, []byte(identity.String()+"\n"), 0600); err != nil {
		t.Fatal(err)
	}
	listen, control := freePort(t), freePort(t)
	config := func(d dbtest.Database) string {
		return drillConfig(t, d, listen, control, public, nil, identity.Recipient().String(), spare.Recipient().String())
	}
	cfg := config(source)
	keyCommand(t, binary, "init-keys", "-out", filepath.Join(filepath.Dir(cfg), "kek"))
	migrate(t, binary, cfg)
	keyCommand(t, binary, "init-ca", "-config", cfg)
	setup := filepath.Join(offline, "setup-token")
	keyCommand(t, binary, "setup-token", "-config", cfg, "-out", setup)
	serve := func(path string) *panel {
		t.Helper()
		p := start(t, binary, path)
		p.ready(t, listen)
		return p
	}
	p := serve(cfg)
	c := client{t: t, base: "http://" + listen}
	const password = "local recovery drill administrator"
	c.must(201, "POST", "/api/v1/setup", "", map[string]string{"setup_token": strings.TrimSpace(string(readDrillFile(t, setup))), "username": "admin", "password": password})
	phoneAtBackup := phone{}
	admin := c.login("admin", password, &phoneAtBackup)
	_, bot := issueToken(t, source.OwnerURL, "admin", "billing", "billing", "entitlements:read", "entitlements:write")
	c.drillPut(bot, "R1", "before-R1", 3, "active", "applied")
	c.drillPut(bot, "R2", "before-R2", 5, "active", "applied")
	c.drillPut(bot, "R3", "before-R3", 2, "revoked", "applied")
	roots := x509.NewCertPool()
	if !roots.AppendCertsFromPEM(readDrillFile(t, filepath.Join(filepath.Dir(cfg), "ca.crt"))) {
		t.Fatal("missing CA")
	}
	online := enrollDrillNode(ctx, c, admin, control, "online", roots)
	late := enrollDrillNode(ctx, c, admin, control, "late", roots)
	if late.Epoch() != 1 {
		t.Fatal("initial epoch")
	}
	original := c.drillAccess(admin, online.NodeID)
	before, _, initial := online.State()
	if len(initial) != 2 || initial[original["R1"]].Version != 3 || initial[original["R2"]].Version != 5 {
		t.Fatal("expected R1 and R2 on the original node")
	}
	archive := filepath.Join(offline, "backup.age")
	t.Log("backing up three rights and two enrolled nodes")
	output := keyCommand(t, binary, "backup", "-config", cfg, "-out", archive)
	digest := fmt.Sprintf("%x", sha256.Sum256(readDrillFile(t, archive)))
	if !strings.Contains(output, "SHA-256: "+digest) {
		t.Fatal("wrong digest")
	}
	keyCommand(t, binary, "verify-backup", "-in", archive, "-identity-file", identityFile, "-sha256", digest)

	// The original panel processes changes that the archive cannot know.
	c.drillPut(bot, "R4", "after-R4", 1, "active", "applied")
	if err := online.Sync(ctx); err != nil {
		t.Fatal(err)
	}
	c.drillPut(bot, "R1", "revoke-R1", 4, "revoked", "applied")
	old := c.drillCommand(admin, online.NodeID)
	old.Epoch = online.Epoch()
	if refused, err := online.PollCommands(ctx); err != nil || len(refused) != 0 || online.CommandRuns() != 1 {
		t.Fatalf("ping: %v %v", refused, err)
	}
	if err := online.StartEngine("drill", []string{original["R2"]}); err != nil {
		t.Fatal(err)
	}
	online.Engine.Traffic(original["R2"], 100, 2000)
	if err := online.Collect(); err != nil {
		t.Fatal(err)
	}
	online.LoseNextUsageAck()
	if _, err := online.Deliver(ctx, nil); !errors.Is(err, testagent.ErrAckLost) {
		t.Fatalf("lost ack: %v", err)
	}
	oldEvidence := online.Evidence()
	ahead, _, _ := online.State()
	if ahead <= before || oldEvidence.CommandSeq != old.Seq || oldEvidence.UsageSeq == 0 {
		t.Fatal("node must be ahead of the backup")
	}
	c0 := c.drillCursor(bot)
	p.stop(t)

	restore := func(suffix string) (string, string, string) {
		t.Helper()
		t.Log("restoring into empty database", suffix)
		path := config(dbtest.RestoreTarget(t, source, suffix))
		keyCommand(t, binary, "restore", "-config", path, "-in", archive, "-identity-file", identityFile, "-sha256", digest)
		p = serve(path)
		device := phoneAtBackup
		admin = c.login("admin", password, &device)
		mark := c.must(200, "GET", restorePath, admin, nil)["recovery_mode"].(map[string]any)
		id := mark["restore_id"].(string)
		if mark["phase"] != float64(1) || mark["backup_sha256"] != digest {
			t.Fatalf("restore mark: %v", mark)
		}
		c.resetCursor(bot, c0)
		signed := filepath.Join(offline, suffix+".json")
		recoveryTool(t, tool, "sign", "-key", private, "-panel-id", online.PanelID(), "-restore-id", id, "-backup-sha256", digest,
			"-from-epoch", "1", "-to-epoch", "5", "-reason", "test restore", "-out", signed)
		keyCommand(t, tool, "verify", "-public-key", public, "-in", signed)
		c.must(200, "POST", "/api/v1/sessions/current/confirmation", admin, map[string]string{"code": device.code(t)})
		return path, id, string(readDrillFile(t, signed))
	}
	_, id1, first := restore("first")
	c1 := c.drillCursor(bot)
	c.must(200, "POST", restorePath+"/epoch-advance", admin, map[string]string{"epoch_advance": first})
	p.stop(t)
	second, id2, signed := restore("second")
	if id1 == id2 {
		t.Fatal("same restore identifier")
	}
	c.resetCursor(bot, c1)
	otherKey, otherFile := filepath.Join(offline, "other.key"), filepath.Join(offline, "other.json")
	recoveryTool(t, tool, "keygen", "-out", otherKey)
	recoveryTool(t, tool, "sign", "-key", otherKey, "-panel-id", online.PanelID(), "-restore-id", id2, "-backup-sha256", digest,
		"-from-epoch", "1", "-to-epoch", "5", "-reason", "wrong test key", "-out", otherFile)
	for _, bad := range []string{first, "{}", string(readDrillFile(t, otherFile))} {
		if r := c.must(409, "POST", restorePath+"/epoch-advance", admin, map[string]string{"epoch_advance": bad}); r["error"] != "epoch_advance_refused" {
			t.Fatalf("invalid signature: %v", r)
		}
	}
	t.Log("both cursors reset, earlier, missing and foreign signatures rejected")
	if err := online.Hello(ctx); err != nil {
		t.Fatal(err)
	}
	checkFrozen(t, ctx, online)
	p.stop(t)
	p = serve(second)
	checkFrozen(t, ctx, online)
	restoreBody := map[string]string{"restore_id": id2}
	finish := func(code string) {
		t.Helper()
		if r := c.must(409, "POST", restorePath+"/finish", admin, restoreBody); r["error"] != code {
			t.Fatalf("finish: %v", r)
		}
	}
	finish("epoch_not_advanced")
	restartCursor := c.drillCursor(bot)
	c.drillPut(bot, "R2", "repeat-R2", 5, "active", "stale")
	c.drillPut(bot, "R4", "after-R4", 1, "active", "applied")
	c.must(200, "POST", restorePath+"/epoch-advance", admin, map[string]string{"epoch_advance": signed})
	if err := online.Hello(ctx); err != nil || online.Epoch() != 5 {
		t.Fatalf("epoch %d: %v", online.Epoch(), err)
	}
	checkFrozen(t, ctx, online)
	p.stop(t)
	p = serve(second)
	checkFrozen(t, ctx, online)
	t.Log("both phases refused delivery across process restarts")
	finish("recovery_incomplete")
	c.reconcileDrill(bot, id2, restartCursor)
	// Usage from after the backup was committed by the original panel,
	// but the node never saw the ACK. Even a repeated upload counts once.
	online.LoseNextUsageAck()
	if _, err := online.Deliver(ctx, nil); !errors.Is(err, testagent.ErrAckLost) {
		t.Fatalf("replayed usage: %v", err)
	}
	if seq, err := online.Deliver(ctx, nil); err != nil || seq != oldEvidence.UsageSeq {
		t.Fatalf("usage seq %d: %v", seq, err)
	}
	usage := c.must(200, "GET", rightsPath+"/R2/usage", bot, nil)["usage"].(map[string]any)
	if usage["up"] != float64(100) || usage["down"] != float64(2000) {
		t.Fatalf("usage: %v", usage)
	}
	finish("recovery_incomplete") // only the missing node remains
	t.Log("revocation reconciled, repeated usage counted once, late node still blocks exit")
	c.must(200, "POST", "/api/v1/nodes/"+late.NodeID+"/declare-unreachable", admin, map[string]string{"reason": "test node is offline"})
	checkFrozen(t, ctx, online)
	if r := c.must(200, "POST", restorePath+"/finish", admin, restoreBody); r["finished"] != true || r["restore_id"] != id2 {
		t.Fatalf("finish: %v", r)
	}
	p.stop(t)
	p = serve(second)
	// The panel must remember the new snapshot requirement and the late
	// node's isolation even if restarted immediately after the commit.
	if denied, err := online.RenewLeases(ctx); err != nil || len(denied) != 3 {
		t.Fatalf("leases before snapshot: %v %v", denied, err)
	}
	if _, _, err := online.ApplyCommand(old); !errors.Is(err, testagent.ErrEpochRefused) {
		t.Fatalf("old command: %v", err)
	}
	if err := online.AdoptAdvance(signed); !errors.Is(err, testagent.ErrAdvanceRefused) {
		t.Fatalf("repeated signature: %v", err)
	}
	if status, r, err := online.ReplayHello(ctx, old.Epoch, oldEvidence); err != nil || status != 409 || r.Error != "epoch_behind" || r.EpochAdvance != "" {
		t.Fatalf("old hello: %d %s, advance offered=%t, %v", status, r.Error, r.EpochAdvance != "", err)
	}
	if err := online.Sync(ctx); !errors.Is(err, testagent.ErrEpochRefused) {
		t.Fatalf("after stale hello: %v", err)
	}
	if err := online.Hello(ctx); err != nil {
		t.Fatal(err)
	}
	if err := late.Sync(ctx); !errors.Is(err, testagent.ErrEpochRefused) {
		t.Fatalf("late before advance: %v", err)
	}
	if err := late.Hello(ctx); err != nil || late.Epoch() != 5 {
		t.Fatalf("late epoch %d: %v", late.Epoch(), err)
	}
	if _, err := late.RenewLeases(ctx); err == nil || !strings.Contains(err.Error(), "recovery_mode") {
		t.Fatalf("late lease: %v", err)
	}
	if _, err := late.PollCommands(ctx); err == nil || err.Error() != "poll: 409" {
		t.Fatalf("late commands: %v", err)
	}
	current := c.drillAccess(admin, online.NodeID)
	for _, agent := range []*testagent.Agent{online, late} {
		n := len(agent.Modes())
		if err := agent.Sync(ctx); err != nil {
			t.Fatal(err)
		}
		seq, _, set := agent.State()
		if seq <= before || (agent == online && seq <= ahead) || !slices.Equal(agent.Modes()[n:], []string{"snapshot", "current"}) {
			t.Fatalf("snapshot: %d %v", seq, agent.Modes()[n:])
		}
		if len(set) != 2 || set[original["R2"]].Version != 5 || set[current["R4"]].Version != 1 {
			t.Fatalf("wrong access set: %v", set)
		}
		if denied, err := agent.RenewLeases(ctx); err != nil || len(denied) != 0 {
			t.Fatalf("leases after snapshot: %v %v", denied, err)
		}
		if state, _ := agent.LeaseState(original["R1"]); state != testagent.LeaseNone {
			t.Fatalf("lease for revoked R1: %s", state)
		}
		for id := range set {
			if state, _ := agent.LeaseState(id); state != testagent.LeaseValid {
				t.Fatalf("lease: %s", state)
			}
		}
	}
	next := c.drillCommand(admin, online.NodeID)
	if next.Seq <= old.Seq {
		t.Fatalf("command number repeated: %d", next.Seq)
	}
	if refused, err := online.PollCommands(ctx); err != nil || len(refused) != 0 || online.CommandRuns() != 2 {
		t.Fatalf("new command: %v %v, runs %d", refused, err, online.CommandRuns())
	}
	if r := c.must(200, "GET", restorePath, admin, nil); r["recovery_mode"] != nil || r["evidence"] != nil {
		t.Fatalf("re-entered recovery: %v", r)
	}
	t.Log("both nodes confirmed fresh snapshots with R2 and R4, old messages rejected")
	p.stop(t)
}

func (c client) reconcileDrill(bot, id, cursor string) {
	c.t.Helper()
	body := map[string]string{"restore_id": id}
	const complete = "/api/v1/reconciliation/complete"
	refused := c.must(409, "POST", complete, bot, body)
	var missing []string
	for _, item := range refused["rights"].([]any) {
		missing = append(missing, item.(map[string]any)["external_id"].(string))
	}
	slices.Sort(missing)
	if refused["error"] != "reconciliation_incomplete" || !slices.Equal(missing, []string{"R1", "R2"}) {
		c.t.Fatalf("active list alone: %v", refused)
	}
	check := func(name string, v int, want string) {
		c.t.Helper()
		r := c.must(200, "POST", "/api/v1/reconciliation/confirm", bot, map[string]any{"restore_id": id, "rights": []map[string]any{{"external_id": name, "version": v, "state": "active"}}})
		if r["results"].([]any)[0].(map[string]any)["result"] != want {
			c.t.Fatalf("confirm %s: %v", name, r)
		}
	}
	check("R2", 5, "confirmed")
	c.drillPut(bot, "R1", "revoke-R1", 4, "revoked", "applied")
	check("R1", 3, "conflict")
	if r := c.must(200, "POST", complete, bot, body); r["completed"] != true {
		c.t.Fatalf("complete: %v", r)
	}
	// Read one page at a time from the new cursor. Only applied changes
	// advance it, including the revocation.
	for _, want := range []string{"R4", "R1", ""} {
		page := c.must(200, "GET", rightsPath+"?limit=1&after="+url.QueryEscape(cursor), bot, nil)
		rows := page["entitlements"].([]any)
		if want == "" && len(rows) == 0 {
			return
		}
		if len(rows) != 1 || rows[0].(map[string]any)["external_id"] != want || cursor == page["next_after"] {
			c.t.Fatalf("changes after restore: %v", page)
		}
		cursor = page["next_after"].(string)
	}
}
