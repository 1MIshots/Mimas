package auth

import (
	"testing"

	"github.com/jackc/pgx/v5"
)

// The advisory lock may already be free while a transaction still has an
// older PostgreSQL snapshot. The database invariant must survive that too.
func TestCodexPR43LastAdministratorWithAnOlderSnapshot(t *testing.T) {
	for _, level := range []pgx.TxIsoLevel{pgx.ReadCommitted, pgx.RepeatableRead} {
		t.Run(string(level), func(t *testing.T) {
			app, _ := migratedPools(t)
			s := newTestService(t, app, DefaultPolicy())
			setUp(t, s)
			second, err := s.CreateAdmin(testCtx(t), "second-admin", password, RoleAdministrator)
			if err != nil {
				t.Fatal(err)
			}
			ctx := testCtx(t)
			tx, err := app.BeginTx(ctx, pgx.TxOptions{IsoLevel: level})
			if err != nil {
				t.Fatal(err)
			}
			defer tx.Rollback(ctx)
			var n int
			if err := tx.QueryRow(ctx, `SELECT count(*) FROM mimas.admins WHERE role='administrator' AND disabled_at IS NULL`).Scan(&n); err != nil || n != 2 {
				t.Fatalf("initial snapshot: %d %v", n, err)
			}
			if _, err := app.Exec(ctx, `UPDATE mimas.admins SET role='operator' WHERE username='admin'`); err != nil {
				t.Fatal(err)
			}
			// The first change committed and released its advisory lock. This
			// second transaction still sees the initial snapshot at RR.
			if _, err := tx.Exec(ctx, `UPDATE mimas.admins SET role='operator' WHERE id=$1`, second.ID); err != nil {
				t.Log("database refused the second demotion")
				return
			}
			if err := tx.Commit(ctx); err != nil {
				t.Log("database refused commit")
				return
			}
			if err := app.QueryRow(ctx, `SELECT count(*) FROM mimas.admins WHERE role='administrator' AND disabled_at IS NULL`).Scan(&n); err != nil {
				t.Fatal(err)
			}
			if n == 0 {
				t.Fatal("both demotions committed and left zero active administrators")
			}
		})
	}
}
