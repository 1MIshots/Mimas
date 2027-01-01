package e2e

import (
	"bytes"
	"crypto/sha256"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/dbtest"
	"github.com/1mishots/mimas/panel/internal/testagent"
	"github.com/jackc/pgx/v5"
)

func writeDrillFile(t *testing.T, path string, value []byte) {
	t.Helper()
	if err := os.WriteFile(path, value, 0600); err != nil {
		t.Fatal(err)
	}
}

// The backup publisher intentionally requires an owner-only output directory.
// testing.T.TempDir promises cleanup, not permission bits for its leaf directory;
// Go 1.27 creates that leaf with 0777 subject to the process umask. Keep the
// archive in a dedicated private child instead of weakening publication checks.
func drillArchivePath(t *testing.T, workspace string) string {
	t.Helper()
	directory := filepath.Join(workspace, "backup")
	if err := os.Mkdir(directory, 0700); err != nil {
		t.Fatal(err)
	}
	return filepath.Join(directory, "copy.age")
}

func runA2(t *testing.T, binary, identityDir string, setup drillSetup, operator drillExchange) drillResult {
	ctx := t.Context()
	dir := t.TempDir()
	public := filepath.Join(dir, "recovery.pub")
	writeDrillFile(t, public, setup.Public)
	listen, control, tunnel := freePort(t), freePort(t), freePort(t)
	_, port, _ := net.SplitHostPort(tunnel)
	cert, key := filepath.Join(dir, "admin.crt"), filepath.Join(dir, "admin.key")
	c := client{t: t, base: "https://" + adminHostname + ":" + port, hc: browserClient(tunnel, adminCertificate(t, cert, key, 1, 0600))}
	billing := client{t: t, base: "http://" + listen}
	config := func(d dbtest.Database) string {
		return drillConfig(t, d, listen, control, public, map[string]string{"hostname": adminHostname, "tunnel_listen": tunnel, "tls_cert_file": cert, "tls_key_file": key}, setup.Recipients...)
	}
	source := dbtest.Fresh(t)
	cfg := config(source)
	keyCommand(t, binary, "init-keys", "-out", filepath.Join(filepath.Dir(cfg), "kek"))
	migrate(t, binary, cfg)
	keyCommand(t, binary, "init-ca", "-config", cfg)
	setupPath := filepath.Join(dir, "setup-token")
	keyCommand(t, binary, "setup-token", "-config", cfg, "-out", setupPath)
	p := start(t, binary, cfg)
	p.ready(t, listen)
	setupToken := strings.TrimSpace(string(readDrillFile(t, setupPath)))
	c.must(201, "POST", "/api/v1/setup", "", map[string]string{"setup_token": setupToken, "username": "admin", "password": adminPassword})
	var device phone
	admin := c.login("admin", adminPassword, &device)
	accounts := c.createDrillAccounts(admin, &device, billing)
	accounts.secrets = append(accounts.secrets, setupToken)
	bot := accounts.bot
	billing.drillPut(bot, "R1", "before-R1", 3, "active", "applied")
	billing.drillPut(bot, "R2", "before-R2", 5, "active", "applied")
	ca := readDrillFile(t, filepath.Join(filepath.Dir(cfg), "ca.crt"))
	roots := x509.NewCertPool()
	if !roots.AppendCertsFromPEM(ca) {
		t.Fatal("CA unavailable")
	}
	online := enrollDrillNode(ctx, c, accounts.operator, control, "online", roots)
	late := enrollDrillNode(ctx, c, admin, control, "late", roots)
	block, _ := pem.Decode(ca)
	if block == nil || fmt.Sprintf("%x", sha256.Sum256(block.Bytes)) != online.PanelID() || online.PanelID() != late.PanelID() {
		t.Fatal("agent panel ID does not match the original CA")
	}
	ids := c.drillAccess(admin, online.NodeID)
	if online.Epoch() != 1 || late.Epoch() != 1 || len(ids) != 2 {
		t.Fatal("wrong original state")
	}
	db, err := pgx.Connect(ctx, source.OwnerURL)
	if err != nil {
		t.Fatal(err)
	}
	var size int64
	err = db.QueryRow(ctx, "SELECT pg_database_size(current_database())").Scan(&size)
	db.Close(ctx)
	if err != nil {
		t.Fatal(err)
	}
	archive := drillArchivePath(t, dir)
	output := keyCommand(t, binary, "backup", "-config", cfg, "-out", archive)
	data := readDrillFile(t, archive)
	digest := fmt.Sprintf("%x", sha256.Sum256(data))
	if !strings.Contains(output, "SHA-256: "+digest) {
		t.Fatal("backup checksum mismatch")
	}
	operator.store(drillCopy{online.PanelID(), digest, data, size})
	if err := os.Remove(archive); err != nil {
		t.Fatal(err)
	}
	billing.drillPut(bot, "R1", "revoke-R1", 4, "revoked", "applied")
	billing.drillPut(bot, "R4", "after-R4", 1, "active", "applied")
	if err := online.Sync(ctx); err != nil {
		t.Fatal(err)
	}
	started := time.Now()
	p.stop(t)
	checkDrillSecrets(t, p.output.String(), accounts.secrets)
	returned := operator.retrieve()
	targetDB := dbtest.RestoreTarget(t, source, "recovered")
	target := config(targetDB)
	if fmt.Sprintf("%x", sha256.Sum256(returned.Archive)) != digest {
		t.Fatal("returned copy changed")
	}
	writeDrillFile(t, archive, returned.Archive)
	identity := filepath.Join(identityDir, "identity")
	writeDrillFile(t, identity, []byte(returned.Identity+"\n"))
	restoring := time.Now()
	keyCommand(t, binary, "restore", "-config", target, "-in", archive, "-identity-file", identity, "-sha256", digest)
	result := drillResult{RestoreMS: time.Since(restoring).Milliseconds()}
	if err := os.Remove(identity); err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(ca, readDrillFile(t, filepath.Join(filepath.Dir(target), "ca.crt"))) {
		t.Fatal("restored CA changed")
	}
	p = start(t, binary, target)
	p.ready(t, listen)
	result.ReadyMS = time.Since(started).Milliseconds()
	c.must(401, "GET", "/api/v1/whoami", accounts.reader, nil)
	billing.must(401, "GET", "/api/v1/users", accounts.revoked, nil)
	admin = c.login("admin", adminPassword, &device)
	accounts.secrets = append(accounts.secrets, admin)
	mark := c.must(200, "GET", restorePath, admin, nil)["recovery_mode"].(map[string]any)
	id := mark["restore_id"].(string)
	if mark["phase"] != float64(1) || mark["backup_sha256"] != digest {
		t.Fatal("wrong recovery marker")
	}
	if err := online.Hello(ctx); err != nil {
		t.Fatal(err)
	}
	checkFrozen(t, ctx, online)
	signed := operator.sign(drillChallenge{online.PanelID(), digest, id})
	c.must(200, "POST", "/api/v1/sessions/current/confirmation", admin, map[string]string{"code": device.code(t)})
	c.must(200, "POST", restorePath+"/epoch-advance", admin, map[string]string{"epoch_advance": signed})
	if err := online.Hello(ctx); err != nil || online.Epoch() != 5 {
		t.Fatalf("advance: %v", err)
	}
	checkFrozen(t, ctx, online)
	cursor := billing.drillCursor(bot)
	billing.drillPut(bot, "R4", "after-R4", 1, "active", "applied")
	billing.reconcileDrill(bot, id, cursor)
	finish := map[string]string{"restore_id": id}
	if c.must(409, "POST", restorePath+"/finish", admin, finish)["error"] != "recovery_incomplete" {
		t.Fatal("missing node did not block exit")
	}
	c.must(200, "POST", "/api/v1/nodes/"+late.NodeID+"/declare-unreachable", admin, map[string]string{"reason": "test node is offline"})
	if c.must(200, "POST", restorePath+"/finish", admin, finish)["finished"] != true {
		t.Fatal("recovery incomplete")
	}
	if err := late.Hello(ctx); err != nil || late.Epoch() != 5 {
		t.Fatalf("late advance: %v", err)
	}
	current := c.drillAccess(admin, online.NodeID)
	for _, agent := range []*testagent.Agent{online, late} {
		if err := agent.Sync(ctx); err != nil {
			t.Fatal(err)
		}
		_, _, set := agent.State()
		if len(set) != 2 || set[ids["R2"]].Version != 5 || set[current["R4"]].Version != 1 {
			t.Fatal("wrong snapshot")
		}
		if denied, err := agent.RenewLeases(ctx); err != nil || len(denied) != 0 {
			t.Fatal("leases denied after snapshot")
		}
		for right, want := range map[string]string{ids["R1"]: testagent.LeaseNone, ids["R2"]: testagent.LeaseValid, current["R4"]: testagent.LeaseValid} {
			if got, _ := agent.LeaseState(right); got != want {
				t.Fatal("wrong lease state")
			}
		}
	}
	result.AccessMS = time.Since(started).Milliseconds()
	if c.must(200, "GET", restorePath, admin, nil)["recovery_mode"] != nil {
		t.Fatal("recovery still active")
	}
	p.stop(t)
	checkDrillSecrets(t, p.output.String(), accounts.secrets)
	// A separate exercise after the RTO measurement. No real credentials.
	configureAfterRestore(t, binary, target)
	p = start(t, binary, target)
	p.ready(t, listen)
	admin = c.login("admin", adminPassword, &device)
	accounts.secrets = append(accounts.secrets, admin)
	recovered, factor, credentials := checkDrillAdminRecovery(t, c, binary, target, admin, device)
	accounts.secrets = append(accounts.secrets, credentials...)
	p.stop(t)
	checkDrillSecrets(t, p.output.String(), accounts.secrets)
	seedDrillAudit(t, targetDB.AppURL)
	p = start(t, binary, target)
	p.ready(t, listen)
	c.checkDrillAudit(recovered, &factor, accounts.secrets)
	p.stop(t)
	checkDrillSecrets(t, p.output.String(), accounts.secrets)
	return result
}

func configureAfterRestore(t *testing.T, binary, cfg string) {
	t.Helper()
	next := filepath.Join(filepath.Dir(cfg), "new-kek")
	keyCommand(t, binary, "init-keys", "-out", next)
	keyCommand(t, binary, "rotate-kek", "-config", cfg, "-new-kek-file", next)
	var settings map[string]any
	if err := json.Unmarshal(readDrillFile(t, cfg), &settings); err != nil {
		t.Fatal(err)
	}
	settings["kek_file"] = next
	settings["audit_retention_days"] = 120
	data, err := json.Marshal(settings)
	if err != nil {
		t.Fatal(err)
	}
	writeDrillFile(t, cfg, data)
	for _, purpose := range []string{"integration-secret", "engine-private"} {
		keyCommand(t, binary, "rotate-dek", "-config", cfg, "-purpose", purpose)
	}
}

func checkDrillAdminRecovery(t *testing.T, c client, binary, cfg, session string, device phone) (string, phone, []string) {
	t.Helper()
	file := filepath.Join(t.TempDir(), "token")
	keyCommand(t, binary, "recovery-token", "-config", cfg, "-account", "admin", "-out", file)
	const password = "new temporary rehearsal password"
	body := map[string]string{"recovery_token": strings.TrimSpace(string(readDrillFile(t, file))), "password": password}
	c.must(200, "POST", "/api/v1/recovery", "", body)
	c.must(401, "GET", "/api/v1/whoami", session, nil)
	c.must(401, "POST", "/api/v1/recovery", "", body)
	var next phone
	session = c.login("admin", password, &next)
	if next.key == "" || next.key == device.key {
		t.Fatal("TOTP was not replaced")
	}
	events := c.must(200, "GET", "/api/v1/audit?action=admin.recover", session, nil)["events"].([]any)
	if len(events) != 1 || events[0].(map[string]any)["actor"].(map[string]any)["kind"] != "host" {
		t.Fatal("expected host recovery audit")
	}
	return session, next, []string{password, next.key, session, body["recovery_token"]}
}
