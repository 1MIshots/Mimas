package entitlements

import (
	"errors"
	"fmt"
	"regexp"
	"strings"
	"testing"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/db"
	"github.com/1mishots/mimas/panel/internal/dbtest"
	"github.com/1mishots/mimas/panel/internal/schema"
)

// ADR-0024 п. 2 and п. 5: the change cursor of an integration names the
// restore of the panel it belongs to. A restore brings back change numbers
// lower than the bot has already read, so a cursor from another restore, or
// from before any (the old integer form), is refused with ErrCursorReset and
// the bot reads everything again from the start.

var uuidV4 = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$`)

func installationFixture(t *testing.T) (*Store, *pgxpool.Pool, string) {
	t.Helper()
	database := dbtest.Fresh(t)
	if _, err := schema.Migrate(testCtx(t), database.OwnerURL); err != nil {
		t.Fatal(err)
	}
	pool, err := db.Open(testCtx(t), database.AppURL)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(pool.Close)
	return New(pool), pool, database.OwnerURL
}

func restoreID(t *testing.T, pool *pgxpool.Pool) string {
	t.Helper()
	var id string
	if err := pool.QueryRow(testCtx(t), `SELECT restore_id::text FROM mimas.installation`).Scan(&id); err != nil {
		t.Fatal(err)
	}
	return id
}

func TestTheCursorBelongsToOneRestoreOfThePanel(t *testing.T) {
	s, pool, ownerURL := installationFixture(t)
	for i := range 3 {
		ev := event(fmt.Sprintf("e%d", i), 1, StateActive)
		ev.ExternalID = fmt.Sprintf("sub-%d", i)
		if _, err := s.Apply(testCtx(t), ev); err != nil {
			t.Fatal(err)
		}
	}
	id := restoreID(t, pool)
	if !uuidV4.MatchString(id) {
		t.Fatalf("the panel has no random restore_id: %q", id)
	}

	page, next, err := s.Changes(testCtx(t), "billing", "", 2)
	if err != nil || len(page) != 2 || next != fmt.Sprintf("%s:%d", id, page[1].ChangeSeq) {
		t.Fatalf("first page: %d %q %v", len(page), next, err)
	}
	rest, last, err := s.Changes(testCtx(t), "billing", next, 10)
	if err != nil || len(rest) != 1 || rest[0].ExternalID != "sub-2" || last != fmt.Sprintf("%s:%d", id, rest[0].ChangeSeq) {
		t.Fatalf("after the cursor: %+v %q %v", rest, last, err)
	}
	if empty, same, err := s.Changes(testCtx(t), "billing", last, 10); err != nil || len(empty) != 0 || same != last {
		t.Fatalf("past the end: %+v %q %v", empty, same, err)
	}
	if empty, start, err := s.Changes(testCtx(t), "crm", "", 10); err != nil || len(empty) != 0 || start != id+":0" {
		t.Fatalf("an integration without rights: %+v %q %v", empty, start, err)
	}

	// Another restore, or no restore at all: read from the start.
	for _, cursor := range []string{"0", "2", "18446744073709551616", "6f1c2b3a-4d5e-4f60-8a7b-9c0d1e2f3a4b:2"} {
		if _, kept, err := s.Changes(testCtx(t), "billing", cursor, 10); !errors.Is(err, ErrCursorReset) || kept != cursor {
			t.Fatalf("cursor %q: %q %v", cursor, kept, err)
		}
	}
	for _, cursor := range []string{"x", "-1", "+1", ":1", id, id + ":", id + ":-1", id + ":+1", id + ":x", id + ":1:2",
		id + ":18446744073709551616", strings.ToUpper(id) + ":1", " " + id + ":1", id + ":1 "} {
		if _, _, err := s.Changes(testCtx(t), "billing", cursor, 10); !errors.Is(err, ErrInvalid) {
			t.Fatalf("cursor %q: %v", cursor, err)
		}
	}
	if _, _, err := s.Changes(testCtx(t), "billing", "", 501); !errors.Is(err, ErrInvalid) {
		t.Fatalf("limit: %v", err)
	}

	// restore gives the panel a new restore_id (as the owner of the schema).
	owner, err := pgx.Connect(testCtx(t), ownerURL)
	if err != nil {
		t.Fatal(err)
	}
	defer owner.Close(testCtx(t))
	const restored = "0b6f6d7e-8c1a-4f2b-9d3e-4a5b6c7d8e9f"
	if _, err := owner.Exec(testCtx(t), `UPDATE mimas.installation SET restore_id = $1`, restored); err != nil {
		t.Fatal(err)
	}
	// One restore_id at a time, even for the owner.
	if _, err := owner.Exec(testCtx(t), `INSERT INTO mimas.installation (singleton, restore_id) VALUES (false, gen_random_uuid())`); err == nil {
		t.Fatal("a second restore_id was stored")
	}
	for _, cursor := range []string{next, last} {
		if _, _, err := s.Changes(testCtx(t), "billing", cursor, 10); !errors.Is(err, ErrCursorReset) {
			t.Fatalf("a cursor from before the restore: %v", err)
		}
	}
	all, again, err := s.Changes(testCtx(t), "billing", "", 10)
	if err != nil || len(all) != 3 || again != fmt.Sprintf("%s:%d", restored, all[2].ChangeSeq) {
		t.Fatalf("reading again after the restore: %d %q %v", len(all), again, err)
	}
}

// A new installation gets its own random restore_id (ADR-0024 п. 2): a
// cursor of one panel never fits another, and the application cannot change
// it.
func TestEveryInstallationHasItsOwnRestoreID(t *testing.T) {
	_, first, _ := installationFixture(t)
	_, second, _ := installationFixture(t)
	a, b := restoreID(t, first), restoreID(t, second)
	if !uuidV4.MatchString(a) || !uuidV4.MatchString(b) || a == b {
		t.Fatalf("restore ids of two installations: %q %q", a, b)
	}
	for _, sql := range []string{
		`UPDATE mimas.installation SET restore_id = gen_random_uuid()`,
		`DELETE FROM mimas.installation`,
		`INSERT INTO mimas.installation (singleton, restore_id) VALUES (false, gen_random_uuid())`,
	} {
		if _, err := first.Exec(testCtx(t), sql); err == nil || !strings.Contains(err.Error(), "permission denied") {
			t.Fatalf("%s: %v", sql, err)
		}
	}
}
