package e2e

import (
	"bytes"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	panelcrypto "github.com/1mishots/mimas/panel/internal/crypto"
	"github.com/1mishots/mimas/panel/internal/db"
	"github.com/1mishots/mimas/panel/internal/dbtest"
)

func keyCommand(t *testing.T, binary string, args ...string) string {
	t.Helper()
	out, err := exec.Command(binary, args...).CombinedOutput()
	if err != nil {
		t.Fatalf("key command: %v\n%s", err, out)
	}
	return string(out)
}
func TestServeRequiresItsOwnKEK(t *testing.T) {
	database := dbtest.Fresh(t)
	binary := build(t)
	listen := freePort(t)
	cfg := settings(t, database, listen)
	migrate(t, binary, cfg)
	original, err := os.ReadFile(filepath.Join(filepath.Dir(cfg), "kek"))
	if err != nil {
		t.Fatal(err)
	}
	p := start(t, binary, cfg)
	p.ready(t, listen)
	p.stop(t)
	file := filepath.Join(filepath.Dir(cfg), "kek")
	if err := os.Rename(file, file+".original"); err != nil {
		t.Fatal(err)
	}
	for _, mode := range []string{"missing", "foreign"} {
		if mode == "foreign" {
			keyCommand(t, binary, "init-keys", "-out", file)
		}
		refused := start(t, binary, cfg)
		select {
		case err := <-refused.exited:
			if err == nil || !strings.Contains(refused.output.String(), "encryption key") {
				t.Fatalf("%s key accepted: %v %s", mode, err, refused.output)
			}
		case <-time.After(15 * time.Second):
			t.Fatal("serve started with missing/foreign KEK")
		}
	}
	if bytes.Contains(p.output.Bytes(), original) {
		t.Fatal("KEK leaked in output")
	}
	// The key file command refuses an existing file without overwriting it.
	before, _ := os.ReadFile(file)
	if out, err := exec.Command(binary, "init-keys", "-out", file).CombinedOutput(); err == nil {
		t.Fatalf("init-keys overwrote: %s", out)
	}
	after, _ := os.ReadFile(file)
	if !bytes.Equal(before, after) {
		t.Fatal("existing key changed")
	}
}

func TestKeyCommandsAndBackgroundReencryption(t *testing.T) {
	d := dbtest.Fresh(t)
	binary := build(t)
	listen := freePort(t)
	cfg := settings(t, d, listen)
	migrate(t, binary, cfg)
	ctx := t.Context()
	owner, err := db.Open(ctx, d.OwnerURL)
	if err != nil {
		t.Fatal(err)
	}
	defer owner.Close()
	if _, err := owner.Exec(ctx, `CREATE TABLE mimas.key_example(id uuid PRIMARY KEY,value bytea);
 COMMENT ON COLUMN mimas.key_example.id IS 'mimas:class=public';
 COMMENT ON COLUMN mimas.key_example.value IS 'mimas:class=secret-encrypted;dek=totp-seed';
 CREATE TRIGGER mimas_envelope_value BEFORE INSERT OR UPDATE ON mimas.key_example FOR EACH ROW EXECUTE FUNCTION mimas.check_encrypted_envelope('value','totp-seed');`); err != nil {
		t.Fatal(err)
	}
	app, err := db.Open(ctx, d.AppURL)
	if err != nil {
		t.Fatal(err)
	}
	defer app.Close()
	oldKey, err := panelcrypto.LoadKeyFile(filepath.Join(filepath.Dir(cfg), "kek"))
	if err != nil {
		t.Fatal(err)
	}
	ring, err := panelcrypto.Open(ctx, app, oldKey)
	if err != nil {
		t.Fatal(err)
	}
	id, err := panelcrypto.NewID()
	if err != nil {
		t.Fatal(err)
	}
	if _, err := app.Exec(ctx, `INSERT INTO mimas.key_example(id) VALUES($1)`, id); err != nil {
		t.Fatal(err)
	}
	loc := panelcrypto.Location{Purpose: "totp-seed", Table: "mimas.key_example", Column: "value", RowID: id}
	marker := []byte("background-secret-must-not-be-logged")
	if err := ring.WriteSecret(ctx, loc, marker); err != nil {
		t.Fatal(err)
	}
	var before []byte
	if err := app.QueryRow(ctx, `SELECT value FROM mimas.key_example WHERE id=$1`, id).Scan(&before); err != nil {
		t.Fatal(err)
	}
	nextFile := filepath.Join(filepath.Dir(cfg), "new-kek")
	keyCommand(t, binary, "init-keys", "-out", nextFile)
	keyCommand(t, binary, "rotate-kek", "-config", cfg, "-new-kek-file", nextFile)
	data, err := os.ReadFile(cfg)
	if err != nil {
		t.Fatal(err)
	}
	var settings map[string]any
	if err := json.Unmarshal(data, &settings); err != nil {
		t.Fatal(err)
	}
	settings["kek_file"] = nextFile
	data, err = json.Marshal(settings)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(cfg, data, 0600); err != nil {
		t.Fatal(err)
	}
	keyCommand(t, binary, "rotate-dek", "-config", cfg, "-purpose", "totp-seed")
	p := start(t, binary, cfg)
	p.ready(t, listen)
	deadline := time.Now().Add(15 * time.Second)
	var value []byte
	for {
		if err := app.QueryRow(ctx, `SELECT value FROM mimas.key_example WHERE id=$1`, id).Scan(&value); err != nil {
			t.Fatal(err)
		}
		if !bytes.Equal(value, before) {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("running serve did not resume reencryption")
		}
		time.Sleep(20 * time.Millisecond)
	}
	key, err := panelcrypto.LoadKeyFile(nextFile)
	if err != nil {
		t.Fatal(err)
	}
	ring, err = panelcrypto.Open(ctx, app, key)
	if err != nil {
		t.Fatal(err)
	}
	plain, err := ring.Decrypt(ctx, loc, value)
	if err != nil || !bytes.Equal(plain, marker) {
		t.Fatalf("cannot read migrated value: %v", err)
	}
	p.stop(t)
	if bytes.Contains(p.output.Bytes(), marker) {
		t.Fatal("secret leaked to program output")
	}
}
