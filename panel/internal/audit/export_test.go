package audit

import (
	"errors"
	"testing"

	"github.com/jackc/pgx/v5/pgconn"
)

func TestAuditExportWithholdsDataWhenItsAuditRecordCannotCommit(t *testing.T) {
	s, app, owner := fixtureWithOwner(t)
	ctx := WithActor(testCtx(t), Actor{Kind: ActorAdmin, ID: "operator-test"})
	if err := RecordAlone(ctx, app, Event{Action: "review.fixture"}); err != nil {
		t.Fatal(err)
	}
	// Refuse the audit event at COMMIT, after the page was already encoded.
	// This tests the real transaction boundary, not a mock of the writer.
	if _, err := owner.Exec(ctx, `
		CREATE FUNCTION mimas.test_reject_export() RETURNS trigger LANGUAGE plpgsql AS $$
		BEGIN
			RAISE EXCEPTION USING ERRCODE = '23514', MESSAGE = 'test refuses export audit';
		END
		$$;
		CREATE CONSTRAINT TRIGGER test_reject_export AFTER INSERT ON mimas.audit_events
		DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
		WHEN (NEW.action = 'audit.export') EXECUTE FUNCTION mimas.test_reject_export();
	`); err != nil {
		t.Fatal(err)
	}

	got, err := s.Export(ctx, Filter{}, 0, nil, 1)
	var pgErr *pgconn.PgError
	if !errors.As(err, &pgErr) || pgErr.Code != "23514" {
		t.Fatalf("want audit commit failure, got %v", err)
	}
	if len(got.Data) != 0 || got.NextAfter != 0 || got.Through != 0 {
		t.Fatal("a page was returned despite a failed audit commit")
	}
	rows, err := s.List(ctx, Filter{}, 0, 10)
	if err != nil || len(rows) != 1 || rows[0].Action != "review.fixture" {
		t.Fatalf("failed export changed the journal: %+v %v", rows, err)
	}
}
