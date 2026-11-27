package restore

import (
	"bytes"
	"context"
	"crypto/aes"
	"crypto/cipher"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	quota "github.com/1mishots/mimas/spikes/a0-06-quota"
)

func postgresCommand(t *testing.T, container, program, database string, input []byte, arguments ...string) []byte {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	args := []string{"exec", "--user", "postgres", "-i", container, program, "--username=postgres", "--dbname=" + database}
	args = append(args, arguments...)
	cmd := exec.CommandContext(ctx, "docker", args...)
	cmd.Stdin = bytes.NewReader(input)
	output, err := cmd.Output()
	if err != nil {
		t.Fatalf("PostgreSQL integration command %s failed", program)
	}
	return output
}

func seal(t *testing.T, key, plain, aad []byte) []byte {
	t.Helper()
	block, err := aes.NewCipher(key)
	if err != nil {
		t.Fatal(err)
	}
	aead, err := cipher.NewGCM(block)
	if err != nil {
		t.Fatal(err)
	}
	nonce := make([]byte, aead.NonceSize())
	if _, err := rand.Read(nonce); err != nil {
		t.Fatal(err)
	}
	return aead.Seal(nonce, nonce, plain, aad)
}

func unseal(t *testing.T, key, encrypted, aad []byte) []byte {
	t.Helper()
	block, err := aes.NewCipher(key)
	if err != nil {
		t.Fatal("restored KEK invalid")
	}
	aead, err := cipher.NewGCM(block)
	if err != nil || len(encrypted) < aead.NonceSize() {
		t.Fatal("restored ciphertext invalid")
	}
	plain, err := aead.Open(nil, encrypted[:aead.NonceSize()], encrypted[aead.NonceSize():], aad)
	if err != nil {
		t.Fatal("restored key cannot authenticate encrypted database value")
	}
	return plain
}

func TestPostgres18RestoreKeepsSecretsAndDoesNotReissueSpentQuota(t *testing.T) {
	container := os.Getenv("MIMAS_PG_CONTAINER")
	if container == "" {
		if os.Getenv("MIMAS_PG_REQUIRED") == "1" {
			t.Fatal("required PostgreSQL container unavailable")
		}
		t.Skip("separate PostgreSQL 18 integration job")
	}
	f := newFixture(t)
	version := strings.TrimSpace(string(postgresCommand(t, container, "psql", "postgres", nil, "-At", "-c", "SHOW server_version")))
	if !strings.HasPrefix(version, "18.") {
		t.Fatalf("expected PostgreSQL 18, got %s", version)
	}
	t.Logf("PostgreSQL %s", version)
	random := make([]byte, 8)
	rand.Read(random)
	prefix := "mimas_restore_" + hex.EncodeToString(random)
	source := prefix + "_source"
	postgresCommand(t, container, "psql", "postgres", []byte("CREATE DATABASE "+source+" TEMPLATE template0;"), "-v", "ON_ERROR_STOP=1")
	// Cleanup stays inside the test's random database namespace.
	cleanupDatabase := func(name string) {
		cmd := exec.Command("docker", "exec", "--user", "postgres", container, "psql", "--dbname=postgres", "-c", "DROP DATABASE IF EXISTS "+name+" WITH (FORCE)")
		cmd.Run()
	}
	t.Cleanup(func() { cleanupDatabase(source) })
	l := quota.NewLedger(20<<20, quota.Policy{MinGrant: 1 << 20, MaxGrant: 20 << 20, Fraction: 1}, "n1")
	snapshot, err := l.Snapshot()
	if err != nil {
		t.Fatal(err)
	}
	f.files["state/quota.json"] = snapshot
	kek := make([]byte, 32)
	dek := make([]byte, 32)
	secret := make([]byte, 64)
	for _, data := range [][]byte{kek, dek, secret} {
		if _, err := rand.Read(data); err != nil {
			t.Fatal(err)
		}
	}
	f.files["keys/kek"] = kek
	wrapped := seal(t, kek, dek, []byte("dek/node-credential/v1"))
	encrypted := seal(t, dek, secret, []byte("credentials.secret/1/key-1"))
	b64 := base64.StdEncoding.EncodeToString
	sql := "CREATE TABLE fixture (id integer PRIMARY KEY, snapshot text NOT NULL, wrapped_dek text NOT NULL, ciphertext text NOT NULL); INSERT INTO fixture VALUES (1,'" + b64(snapshot) + "','" + b64(wrapped) + "','" + b64(encrypted) + "');"
	postgresCommand(t, container, "psql", source, []byte(sql), "-v", "ON_ERROR_STOP=1")
	f.files["db.dump"] = postgresCommand(t, container, "pg_dump", source, nil, "--format=custom", "--no-owner", "--no-privileges")
	backup := f.create(t)
	backupBytes, err := os.ReadFile(backup)
	if err != nil {
		t.Fatal(err)
	}
	digest := sha256.Sum256(backupBytes)
	// The source database is gone. All remaining reads must come from the dump.
	postgresCommand(t, container, "psql", "postgres", []byte("DROP DATABASE "+source+";"), "-v", "ON_ERROR_STOP=1")
	for i := range kek {
		kek[i] = 0
	}
	delete(f.files, "keys/kek")
	// The node consumed the whole budget after the backup was taken.
	n := quota.NewNode("n1")
	lease, err := l.Grant("n1", 20<<20)
	if err != nil {
		t.Fatal(err)
	}
	if err := n.InstallLease(lease); err != nil {
		t.Fatal(err)
	}
	n.Collect(20 << 20)
	for i, identity := range f.identities[:2] {
		dir, _, err := RestoreVerified(context.Background(), f.age, backup, identity, t.TempDir(), hex.EncodeToString(digest[:]))
		if err != nil {
			t.Fatal(err)
		}
		destination := prefix + "_restored_" + string(rune('a'+i))
		postgresCommand(t, container, "psql", "postgres", []byte("CREATE DATABASE "+destination+" TEMPLATE template0;"), "-v", "ON_ERROR_STOP=1")
		t.Cleanup(func() { cleanupDatabase(destination) })
		dump, err := os.ReadFile(filepath.Join(dir, "db.dump"))
		if err != nil {
			t.Fatal(err)
		}
		postgresCommand(t, container, "pg_restore", destination, dump, "--exit-on-error", "--single-transaction", "--no-owner", "--no-privileges")
		row := strings.TrimSpace(string(postgresCommand(t, container, "psql", destination, nil, "-At", "-c", "SELECT snapshot || ':' || wrapped_dek || ':' || ciphertext FROM fixture WHERE id=1")))
		parts := strings.Split(row, ":")
		if len(parts) != 3 {
			t.Fatal("restored database row missing")
		}
		decoded := make([][]byte, 3)
		for j := range parts {
			decoded[j], err = base64.StdEncoding.DecodeString(parts[j])
			if err != nil {
				t.Fatal("restored database encoding invalid")
			}
		}
		restoredKEK, err := os.ReadFile(filepath.Join(dir, "keys/kek"))
		if err != nil {
			t.Fatal(err)
		}
		restoredDEK := unseal(t, restoredKEK, decoded[1], []byte("dek/node-credential/v1"))
		if !bytes.Equal(unseal(t, restoredDEK, decoded[2], []byte("credentials.secret/1/key-1")), secret) {
			t.Fatal("restored credential differs")
		}
		r, err := quota.RestoreLedger(decoded[0])
		if err != nil {
			t.Fatal(err)
		}
		if _, err := r.Grant("n1", 1<<20); !errors.Is(err, quota.ErrRecovery) {
			t.Fatal("old database issued quota before reconciliation")
		}
		if err := r.Reconcile(n.Inventory()); err != nil {
			t.Fatal(err)
		}
		if err := r.ExitRecovery("integration-test"); err != nil {
			t.Fatal(err)
		}
		if got := r.Totals(); got.Confirmed != 20<<20 || got.Free != 0 {
			t.Fatal("restored usage or free quota differs after reconciliation")
		}
		if _, err := r.Grant("n1", 1<<20); err == nil {
			t.Fatal("restored old database issued a second open lease")
		}
		id, used, ok := n.CloseRequest()
		if !ok {
			t.Fatal("node budget disappeared")
		}
		if err := r.Close(id, used); err != nil {
			t.Fatal(err)
		}
		if _, err := r.Grant("n1", 1<<20); !errors.Is(err, quota.ErrExhausted) {
			t.Fatal("restored old database reissued spent bytes")
		}
		t.Logf("recipient %d: fresh database restored, KEK/DEK/credential authenticated, spent quota not reissued", i+1)
	}
}
