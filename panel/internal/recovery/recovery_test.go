package recovery_test

import (
	"context"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/db"
	"github.com/1mishots/mimas/panel/internal/dbtest"
	"github.com/1mishots/mimas/panel/internal/recovery"
	"github.com/1mishots/mimas/panel/internal/schema"
)

func testCtx(t *testing.T) context.Context {
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	t.Cleanup(cancel)
	return ctx
}

func pools(t *testing.T) (owner, app *pgxpool.Pool) {
	t.Helper()
	d := dbtest.Fresh(t)
	if _, err := schema.Migrate(testCtx(t), d.OwnerURL); err != nil {
		t.Fatal(err)
	}
	owner, err := pgxpool.New(testCtx(t), d.OwnerURL)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(owner.Close)
	app, err = db.Open(testCtx(t), d.AppURL)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(app.Close)
	return owner, app
}

const mark = `INSERT INTO mimas.recovery_mode (restore_id, backup_sha256, backup_created_at)
	VALUES ('3f1d2c4b-5a69-4e7f-8a9b-0c1d2e3f4a5b', repeat('ab', 32), '2026-12-01T03:00:00Z')`

func TestTheMarkIsReadAndRefusesHandingOut(t *testing.T) {
	owner, app := pools(t)
	if err := recovery.Refuse(testCtx(t), app); err != nil {
		t.Fatalf("no mark: %v", err)
	}
	if m, err := recovery.Current(testCtx(t), app); m != nil || err != nil {
		t.Fatalf("no mark: %+v %v", m, err)
	}
	if _, err := owner.Exec(testCtx(t), mark); err != nil {
		t.Fatal(err)
	}
	if err := recovery.Refuse(testCtx(t), app); !errors.Is(err, recovery.ErrActive) {
		t.Fatalf("with the mark: %v", err)
	}
	m, err := recovery.Current(testCtx(t), app)
	if err != nil || m == nil {
		t.Fatalf("mark: %+v %v", m, err)
	}
	if m.RestoreID != "3f1d2c4b-5a69-4e7f-8a9b-0c1d2e3f4a5b" || m.BackupSHA256 != strings.Repeat("ab", 32) || m.Phase != 1 ||
		!m.BackupCreatedAt.Equal(time.Date(2026, 12, 1, 3, 0, 0, 0, time.UTC)) || m.StartedAt.IsZero() {
		t.Fatalf("mark: %+v", m)
	}
}

// Only restore, as the owner of the schema, sets the mark: the application
// role can neither set, change nor lift it (ADR-0024 п. 3: a restart or a
// request does not end the mode).
func TestTheApplicationRoleCannotSetChangeOrLiftTheMark(t *testing.T) {
	owner, app := pools(t)
	if _, err := app.Exec(testCtx(t), mark); err == nil {
		t.Fatal("the application role set the mark")
	}
	if _, err := owner.Exec(testCtx(t), mark); err != nil {
		t.Fatal(err)
	}
	for what, sql := range map[string]string{
		"change the phase": `UPDATE mimas.recovery_mode SET phase = 2`,
		"lift the mark":    `DELETE FROM mimas.recovery_mode`,
		"truncate it":      `TRUNCATE mimas.recovery_mode`,
	} {
		if _, err := app.Exec(testCtx(t), sql); err == nil {
			t.Errorf("the application role could %s", what)
		}
	}
	if err := recovery.Refuse(testCtx(t), app); !errors.Is(err, recovery.ErrActive) {
		t.Fatalf("the mark after the attempts: %v", err)
	}
}

func TestTheMarkIsOneWellFormedRow(t *testing.T) {
	owner, _ := pools(t)
	if _, err := owner.Exec(testCtx(t), mark); err != nil {
		t.Fatal(err)
	}
	for what, sql := range map[string]string{
		"a second mark": mark,
		"a second row": `INSERT INTO mimas.recovery_mode (singleton, restore_id, backup_sha256, backup_created_at)
			VALUES (false, gen_random_uuid(), repeat('cd', 32), now())`,
		"an unknown phase": `UPDATE mimas.recovery_mode SET phase = 3`,
		"a short hash":     `UPDATE mimas.recovery_mode SET backup_sha256 = repeat('ab', 31)`,
		"an upper hash":    `UPDATE mimas.recovery_mode SET backup_sha256 = repeat('AB', 32)`,
	} {
		if _, err := owner.Exec(testCtx(t), sql); err == nil {
			t.Errorf("accepted %s", what)
		}
	}
}
