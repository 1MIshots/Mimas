package backup

import (
	"context"
	"errors"
	"path/filepath"
	"strings"
	"testing"

	panelcrypto "github.com/1mishots/mimas/panel/internal/crypto"
	"github.com/1mishots/mimas/panel/internal/db"
	"github.com/1mishots/mimas/panel/internal/dbtest"
	"github.com/1mishots/mimas/panel/internal/schema"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

func snapshotFixture(t *testing.T) (dbtest.Database, *pgxpool.Pool, *pgxpool.Pool, panelcrypto.Key) {
	t.Helper()
	d := dbtest.Fresh(t)
	ctx := t.Context()
	if _, err := schema.Migrate(ctx, d.OwnerURL); err != nil {
		t.Fatal(err)
	}
	owner, err := db.Open(ctx, d.OwnerURL)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(owner.Close)
	app, err := db.Open(ctx, d.AppURL)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(app.Close)
	path := filepath.Join(t.TempDir(), "kek")
	if err := panelcrypto.InitKeyFile(path); err != nil {
		t.Fatal(err)
	}
	key, err := panelcrypto.LoadKeyFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := panelcrypto.Open(ctx, app, key); err != nil {
		t.Fatal(err)
	}
	return d, owner, app, key
}

func TestSnapshotSharesTheDumpViewAndRefusesApplicationRole(t *testing.T) {
	_, owner, app, key := snapshotFixture(t)
	ctx := t.Context()
	called := false
	err := WithSnapshot(ctx, owner, key, "test-build", func(id string, m Manifest) error {
		called = true
		want, _ := schema.ExpectedVersion()
		if m.SchemaVersion != want || m.ControlEpoch != 1 || m.CreatedAt.IsZero() || m.PanelVersion != "test-build" || m.PostgreSQLVersion == "" {
			t.Fatalf("incomplete snapshot metadata: %+v", m)
		}
		// A commit after export must be absent in the dump's imported view.
		if _, err := owner.Exec(ctx, `INSERT INTO mimas.users(handle) VALUES('after-export')`); err != nil {
			return err
		}
		tx, err := owner.BeginTx(ctx, pgx.TxOptions{IsoLevel: pgx.RepeatableRead, AccessMode: pgx.ReadOnly})
		if err != nil {
			return err
		}
		defer tx.Rollback(ctx)
		if _, err := tx.Exec(ctx, "SET TRANSACTION SNAPSHOT '"+strings.ReplaceAll(id, "'", "''")+"'"); err != nil {
			return err
		}
		var count int
		if err := tx.QueryRow(ctx, `SELECT count(*) FROM mimas.users WHERE handle='after-export'`).Scan(&count); err != nil {
			return err
		}
		if count != 0 {
			t.Fatal("dump did not import the manifest's snapshot")
		}
		return nil
	})
	if err != nil || !called {
		t.Fatalf("export snapshot: called=%v err=%v", called, err)
	}
	if err := WithSnapshot(ctx, app, key, "test-build", func(string, Manifest) error { t.Fatal("application role was allowed to export"); return nil }); !errors.Is(err, ErrSnapshot) {
		t.Fatalf("application role: %v", err)
	}
}

func TestSnapshotRefusesWrongKeyAndPropagatesDumpFailure(t *testing.T) {
	_, owner, _, key := snapshotFixture(t)
	ctx := t.Context()
	path := filepath.Join(t.TempDir(), "wrong-kek")
	if err := panelcrypto.InitKeyFile(path); err != nil {
		t.Fatal(err)
	}
	wrong, err := panelcrypto.LoadKeyFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if err := WithSnapshot(ctx, owner, wrong, "test", func(string, Manifest) error { t.Fatal("dump ran with an unrelated key"); return nil }); err == nil {
		t.Fatal("wrong key accepted")
	}
	want := errors.New("synthetic dump failure")
	if err := WithSnapshot(ctx, owner, key, "test", func(string, Manifest) error { return want }); !errors.Is(err, want) {
		t.Fatalf("dump failure lost: %v", err)
	}
	// An interrupted dump must not leave the exporter connection pinned.
	if _, err := owner.Exec(context.Background(), "SELECT 1"); err != nil {
		t.Fatal(err)
	}
}

func TestSnapshotRecordsPersistedHighWaterMarks(t *testing.T) {
	_, owner, _, key := snapshotFixture(t)
	ctx := t.Context()
	var node, instance, user string
	if err := owner.QueryRow(ctx, `INSERT INTO mimas.nodes(name,control_epoch,command_seq) VALUES('backup-node',4,17) RETURNING id::text`).Scan(&node); err != nil {
		t.Fatal(err)
	}
	if _, err := owner.Exec(ctx, `INSERT INTO mimas.usage_progress(node_id,acked_seq,counter_epoch,collected_id) VALUES($1,9,3,7)`, node); err != nil {
		t.Fatal(err)
	}
	if err := owner.QueryRow(ctx, `INSERT INTO mimas.engine_instances(node_id,name) VALUES($1,'main') RETURNING id::text`, node).Scan(&instance); err != nil {
		t.Fatal(err)
	}
	if _, err := owner.Exec(ctx, `INSERT INTO mimas.access_states(engine_instance_id,seq,hash,base_seq,base_hash,applied_seq,applied_hash,applied_at) VALUES($1,8,$2,1,$2,5,$2,now())`, instance, strings.Repeat("a", 64)); err != nil {
		t.Fatal(err)
	}
	if err := owner.QueryRow(ctx, `INSERT INTO mimas.users(handle) VALUES('backup-counter-user') RETURNING id::text`).Scan(&user); err != nil {
		t.Fatal(err)
	}
	if _, err := owner.Exec(ctx, `INSERT INTO mimas.entitlements(user_id,source,version,change_seq) VALUES($1,'local',1,123)`, user); err != nil {
		t.Fatal(err)
	}
	var restoreID string
	if err := owner.QueryRow(ctx, `SELECT restore_id::text FROM mimas.installation`).Scan(&restoreID); err != nil {
		t.Fatal(err)
	}
	if err := WithSnapshot(ctx, owner, key, "test", func(_ string, m Manifest) error {
		if m.RestoreID != restoreID {
			t.Fatalf("manifest restore_id %q, the panel's is %q", m.RestoreID, restoreID)
		}
		if m.ChangeHighWater != 123 || len(m.Nodes) != 1 || m.Nodes[0] != (NodeMark{NodeID: node, ControlEpoch: 4, CommandHighWater: 17, UsageAckedSeq: 9, UsageCounterEpoch: 3, UsageCollectionID: 7}) {
			t.Fatal("manifest lost persisted node/cursor counters")
		}
		if len(m.AccessStates) != 1 || m.AccessStates[0] != (AccessMark{EngineInstanceID: instance, Version: 8, AppliedVersion: 5}) {
			t.Fatal("manifest lost access-state version counters")
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
}
