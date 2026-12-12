package e2e

import (
	"bytes"
	"crypto/sha256"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"testing"

	"filippo.io/age"
	"github.com/1mishots/mimas/panel/internal/backup"
)

// A2 step 12 runs the same scenario in the regular test suite and in
// the optional isolated VPS drill. Only the transport to the operator
// differs. This test never needs SSH or the owner's keys.
func TestA2Lifecycle(t *testing.T) {
	for _, name := range []string{"pg_dump", "pg_restore"} {
		if _, err := exec.LookPath(name); err != nil {
			if os.Getenv("MIMAS_TEST_DATABASE_REQUIRED") == "1" {
				t.Fatal(err)
			}
			t.Skip("requires PostgreSQL 18 tools")
		}
	}
	if os.Getenv("MIMAS_TEST_DATABASE_URL") == "" && os.Getenv("MIMAS_TEST_DATABASE_REQUIRED") != "1" {
		t.Skip("requires a disposable PostgreSQL cluster")
	}
	op := newDrillOperator(t)
	runA2(t, build(t), t.TempDir(), op.setup, op)
}

type drillSetup struct {
	Public     []byte
	Recipients []string
}
type drillCopy struct {
	Panel, Digest string
	Archive       []byte
	DBBytes       int64
}
type drillReturn struct {
	Archive  []byte
	Identity string
}
type drillChallenge struct{ Panel, Digest, Restore string }
type drillResult struct{ RestoreMS, ReadyMS, AccessMS int64 }

type drillExchange interface {
	store(drillCopy)
	retrieve() drillReturn
	sign(drillChallenge) string
}

type drillOperator struct {
	t                   *testing.T
	dir, tool, key, pub string
	setup               drillSetup
	identities          []*age.X25519Identity
	saved               drillCopy
}

func newDrillOperator(t *testing.T) *drillOperator {
	t.Helper()
	dir := t.TempDir()
	tool := buildCommand(t, "mimas-recovery")
	key, pub := filepath.Join(dir, "recovery.key"), filepath.Join(dir, "recovery.pub")
	recoveryTool(t, tool, "keygen", "-out", key, "-public-out", pub)
	setup := drillSetup{Public: readDrillFile(t, pub)}
	var identities []*age.X25519Identity
	for range 2 {
		id, err := age.GenerateX25519Identity()
		if err != nil {
			t.Fatal(err)
		}
		identities = append(identities, id)
		setup.Recipients = append(setup.Recipients, id.Recipient().String())
	}

	return &drillOperator{t: t, dir: dir, tool: tool, key: key, pub: pub, setup: setup, identities: identities}
}

func (op *drillOperator) store(copy drillCopy) {
	t := op.t
	t.Helper()
	if copy.DBBytes <= 0 || copy.Panel == "" || fmt.Sprintf("%x", sha256.Sum256(copy.Archive)) != copy.Digest {
		t.Fatal("invalid source measurements or digest")
	}
	for i, id := range op.identities {
		m, err := backup.Verify(t.Context(), bytes.NewReader(copy.Archive), []age.Identity{id}, copy.Digest, op.dir)
		if err != nil || m.ControlEpoch != 1 || len(m.Nodes) != 2 || len(m.Parts) != 4 {
			t.Fatalf("recipient %d: unexpected manifest or error %v", i+1, err)
		}
		t.Logf("recipient %d verified locally, schema %d, PostgreSQL %s", i+1, m.SchemaVersion, m.PostgreSQLVersion)
	}
	t.Logf("database %d bytes, encrypted archive %d bytes", copy.DBBytes, len(copy.Archive))

	op.saved = copy
}

func (op *drillOperator) retrieve() drillReturn {
	return drillReturn{op.saved.Archive, op.identities[0].String()}
}

func (op *drillOperator) sign(ask drillChallenge) string {
	t, copy := op.t, op.saved
	t.Helper()
	if ask.Panel != copy.Panel || ask.Digest != copy.Digest || ask.Restore == "" {
		t.Fatal("unexpected signing request")
	}
	signed := filepath.Join(op.dir, "advance.json")
	recoveryTool(t, op.tool, "sign", "-key", op.key, "-panel-id", copy.Panel, "-restore-id", ask.Restore, "-backup-sha256", copy.Digest, "-from-epoch", "1", "-to-epoch", "5", "-reason", "A2 isolated rehearsal", "-out", signed)
	keyCommand(t, op.tool, "verify", "-public-key", op.pub, "-in", signed)

	return string(readDrillFile(t, signed))
}
