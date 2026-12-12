package recovery_test

import (
	"crypto/ed25519"
	"errors"
	"fmt"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/epochadvance"
	"github.com/1mishots/mimas/panel/internal/recovery"
)

const (
	markRestore = "3f1d2c4b-5a69-4e7f-8a9b-0c1d2e3f4a5b"
	panelID     = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
)

var (
	recoveryKey = ed25519.NewKeyFromSeed([]byte("mimas recovery key for the tests"))
	otherKey    = ed25519.NewKeyFromSeed([]byte("another key, not the panel's one"))
	nonceSeq    = 0
)

// advance returns a valid EpochAdvance for the test mark: from 1 to 5,
// issued now, for an hour.
func advance(now time.Time) epochadvance.Advance {
	nonceSeq++
	return epochadvance.Advance{
		Type: epochadvance.Type, PanelID: panelID, RestoreID: markRestore, BackupSHA256: strings.Repeat("ab", 32),
		FromEpoch: 1, ToEpoch: 5, IssuedAt: now.UTC().Format(epochadvance.TimeLayout),
		NotAfter: now.Add(time.Hour).UTC().Format(epochadvance.TimeLayout),
		Nonce:    fmt.Sprintf("%032x", nonceSeq), Reason: "restore of the test copy",
	}
}

func sign(t *testing.T, key ed25519.PrivateKey, a epochadvance.Advance) []byte {
	t.Helper()
	signed, err := epochadvance.Sign(key, a)
	if err != nil {
		t.Fatal(err)
	}
	return signed
}

func upload(t *testing.T, app *pgxpool.Pool, signed []byte, now time.Time) (epochadvance.Advance, error) {
	t.Helper()
	return recovery.AdvanceEpoch(testCtx(t), app, recoveryKey.Public().(ed25519.PublicKey), panelID, signed, now)
}

func state(t *testing.T, app *pgxpool.Pool) (epoch int64, phase int) {
	t.Helper()
	if err := app.QueryRow(testCtx(t), `SELECT (SELECT epoch FROM mimas.control_epoch), coalesce((SELECT phase FROM mimas.recovery_mode), 0)`).
		Scan(&epoch, &phase); err != nil {
		t.Fatal(err)
	}
	return epoch, phase
}

func audited(t *testing.T, app *pgxpool.Pool, outcome string) int {
	t.Helper()
	var n int
	if err := app.QueryRow(testCtx(t), `SELECT count(*) FROM mimas.audit_events WHERE action = 'panel.epoch_advance' AND outcome = $1`,
		outcome).Scan(&n); err != nil {
		t.Fatal(err)
	}
	return n
}

// ADR-0024 п. 4 (A2 step 9г): a signed EpochAdvance for this restore,
// from the panel's epoch to one above every known epoch, moves the panel to
// phase 2 and sets its epoch. The change is audited.
func TestAnEpochAdvanceMovesToPhaseTwo(t *testing.T) {
	owner, app := pools(t)
	node := addNode(t, owner, "eu-1")
	if _, err := owner.Exec(testCtx(t), mark); err != nil {
		t.Fatal(err)
	}
	if err := record(t, app, node, 4, evidence(9, 1, 3, 2, hash("a"))); err != nil {
		t.Fatal(err)
	}
	now := time.Now()
	a := advance(now)
	got, err := upload(t, app, sign(t, recoveryKey, a), now)
	if err != nil {
		t.Fatal(err)
	}
	if got != a {
		t.Fatalf("returned %+v", got)
	}
	if epoch, phase := state(t, app); epoch != 5 || phase != 2 {
		t.Fatalf("after the advance: epoch %d phase %d", epoch, phase)
	}
	var nonce, reason string
	var from, to int64
	if err := app.QueryRow(testCtx(t), `SELECT nonce, from_epoch, to_epoch, reason FROM mimas.epoch_advances`).Scan(&nonce, &from, &to, &reason); err != nil ||
		nonce != a.Nonce || from != 1 || to != 5 || reason != a.Reason {
		t.Fatalf("accepted advance %q %d %d %q %v", nonce, from, to, reason, err)
	}
	var details string
	if err := app.QueryRow(testCtx(t), `SELECT details::text FROM mimas.audit_events WHERE action = 'panel.epoch_advance' AND outcome = 'accepted'`).
		Scan(&details); err != nil {
		t.Fatal(err)
	}
	for _, want := range []string{`"from_epoch": 1`, `"to_epoch": 5`, `"restore_id": "` + markRestore, `"nonce": "` + a.Nonce} {
		if !strings.Contains(details, want) {
			t.Errorf("audit details %s lack %s", details, want)
		}
	}
}

// Every refused EpochAdvance leaves the epoch and the phase as they were,
// says why and is audited as refused.
func TestEpochAdvancesAreRefused(t *testing.T) {
	owner, app := pools(t)
	node := addNode(t, owner, "eu-1")
	if _, err := owner.Exec(testCtx(t), mark); err != nil {
		t.Fatal(err)
	}
	if err := record(t, app, node, 4, evidence(0, 0, 0, 0, "")); err != nil {
		t.Fatal(err)
	}
	now := time.Now()
	change := func(f func(*epochadvance.Advance)) []byte {
		a := advance(now)
		f(&a)
		return sign(t, recoveryKey, a)
	}
	cases := []struct {
		name   string
		signed []byte
		at     time.Time
		says   string
	}{
		{"not signed", []byte(`{"advance":"e30=","signature":""}`), now, "base64"},
		{"another key", sign(t, otherKey, advance(now)), now, "signature"},
		{"another panel", change(func(a *epochadvance.Advance) { a.PanelID = strings.Repeat("f", 64) }), now, "panel_id"},
		{"another restore", change(func(a *epochadvance.Advance) { a.RestoreID = "11111111-2222-4333-8444-555555555555" }), now, "another restore"},
		{"another copy", change(func(a *epochadvance.Advance) { a.BackupSHA256 = strings.Repeat("cd", 32) }), now, "another restore"},
		{"from another epoch", change(func(a *epochadvance.Advance) { a.FromEpoch, a.ToEpoch = 2, 6 }), now, "from_epoch 2"},
		{"to a reported epoch", change(func(a *epochadvance.Advance) { a.ToEpoch = 4 }), now, "above every known epoch (4)"},
		{"expired", sign(t, recoveryKey, advance(now)), now.Add(2 * time.Hour), "expired"},
	}
	for i, c := range cases {
		_, err := upload(t, app, c.signed, c.at)
		if !errors.Is(err, recovery.ErrAdvanceRefused) || !strings.Contains(err.Error(), c.says) {
			t.Errorf("%s: %v", c.name, err)
		}
		if epoch, phase := state(t, app); epoch != 1 || phase != 1 {
			t.Fatalf("%s changed the panel: epoch %d phase %d", c.name, epoch, phase)
		}
		if n := audited(t, app, "refused"); n != i+1 {
			t.Errorf("%s: %d refusals audited", c.name, n)
		}
	}

	// Accepted once; the same file again, and any other, are refused: the
	// mark is in phase 2 now.
	first := sign(t, recoveryKey, advance(now))
	if _, err := upload(t, app, first, now); err != nil {
		t.Fatal(err)
	}
	if _, err := upload(t, app, first, now); !errors.Is(err, recovery.ErrAdvanceRefused) || !strings.Contains(err.Error(), "already accepted") {
		t.Fatalf("the same advance again: %v", err)
	}
	if epoch, phase := state(t, app); epoch != 5 || phase != 2 {
		t.Fatalf("after a repeat: epoch %d phase %d", epoch, phase)
	}

	// Outside recovery mode nothing is accepted.
	if _, err := owner.Exec(testCtx(t), `DELETE FROM mimas.recovery_mode`); err != nil {
		t.Fatal(err)
	}
	if _, err := upload(t, app, change(func(a *epochadvance.Advance) { a.FromEpoch, a.ToEpoch = 5, 6 }), now); !errors.Is(err, recovery.ErrAdvanceRefused) ||
		!strings.Contains(err.Error(), "not in recovery mode") {
		t.Fatalf("outside recovery mode: %v", err)
	}
}

// A nonce is accepted once (plan Т6): a copy restored again gets a new
// restore_id, and an advance reusing an accepted nonce is refused even when
// everything else is right.
func TestANonceIsAcceptedOnce(t *testing.T) {
	owner, app := pools(t)
	if _, err := owner.Exec(testCtx(t), mark); err != nil {
		t.Fatal(err)
	}
	now := time.Now()
	a := advance(now)
	if _, err := upload(t, app, sign(t, recoveryKey, a), now); err != nil {
		t.Fatal(err)
	}
	if _, err := owner.Exec(testCtx(t), `DELETE FROM mimas.recovery_mode; INSERT INTO mimas.recovery_mode (restore_id, backup_sha256, backup_created_at)
		VALUES ('11111111-2222-4333-8444-555555555555', repeat('ab', 32), now())`); err != nil {
		t.Fatal(err)
	}
	again := a
	again.RestoreID, again.FromEpoch, again.ToEpoch = "11111111-2222-4333-8444-555555555555", 5, 6
	if _, err := upload(t, app, sign(t, recoveryKey, again), now); !errors.Is(err, recovery.ErrAdvanceRefused) || !strings.Contains(err.Error(), "nonce") {
		t.Fatalf("a used nonce: %v", err)
	}
	if epoch, phase := state(t, app); epoch != 5 || phase != 1 {
		t.Fatalf("after a used nonce: epoch %d phase %d", epoch, phase)
	}
}

// The database keeps the rules itself (plan Т4): the application role
// cannot write the mark or the accepted advances, and the function refuses
// an expired advance whatever clock the caller used.
func TestTheDatabaseGuardsTheEpochAdvance(t *testing.T) {
	owner, app := pools(t)
	if _, err := owner.Exec(testCtx(t), mark); err != nil {
		t.Fatal(err)
	}
	for name, sql := range map[string]string{
		"phase by hand":   `UPDATE mimas.recovery_mode SET phase = 2`,
		"advance by hand": `INSERT INTO mimas.epoch_advances (nonce, restore_id, from_epoch, to_epoch, issued_at, not_after, reason) VALUES (repeat('a', 32), gen_random_uuid(), 1, 2, now(), now(), 'x')`,
		"expired": `SELECT mimas.recovery_accept_advance('` + markRestore + `', repeat('ab', 32), 1, 5, repeat('b', 32),
			now() - interval '2 hours', now() - interval '1 second', 'late', 'f')`,
		// The file a node will get is kept with the advance (A2 step 9д):
		// the function of migration 28 alone is not the application's.
		"without the file": `SELECT mimas.recovery_advance_epoch('` + markRestore + `', repeat('ab', 32), 1, 5, repeat('b', 32),
			now(), now() + interval '1 hour', 'in time')`,
		"no file": `SELECT mimas.recovery_accept_advance('` + markRestore + `', repeat('ab', 32), 1, 5, repeat('b', 32),
			now(), now() + interval '1 hour', 'in time', NULL)`,
		"an empty file": `SELECT mimas.recovery_accept_advance('` + markRestore + `', repeat('ab', 32), 1, 5, repeat('b', 32),
			now(), now() + interval '1 hour', 'in time', '')`,
		"a file too large": `SELECT mimas.recovery_accept_advance('` + markRestore + `', repeat('ab', 32), 1, 5, repeat('b', 32),
			now(), now() + interval '1 hour', 'in time', repeat('f', 4097))`,
	} {
		if _, err := app.Exec(testCtx(t), sql); err == nil {
			t.Errorf("%s accepted", name)
		}
	}
	if epoch, phase := state(t, app); epoch != 1 || phase != 1 {
		t.Fatalf("the panel changed: epoch %d phase %d", epoch, phase)
	}
	if signed, err := recovery.PendingAdvance(testCtx(t), app, "00000000-0000-4000-8000-000000000001"); err != nil || signed != "" {
		t.Fatalf("pending in phase 1: %q %v", signed, err)
	}
	if _, err := app.Exec(testCtx(t), `SELECT mimas.recovery_accept_advance('`+markRestore+`', repeat('ab', 32), 1, 5, repeat('b', 32),
		now(), now() + interval '1 hour', 'in time', 'the signed file')`); err != nil {
		t.Fatalf("a valid call: %v", err)
	}
	// In phase 2 the accepted file is what a node behind the panel gets;
	// after the mode, nothing.
	if signed, err := recovery.PendingAdvance(testCtx(t), app, "00000000-0000-4000-8000-000000000001"); err != nil || signed != "the signed file" {
		t.Fatalf("pending in phase 2: %q %v", signed, err)
	}
	if _, err := owner.Exec(testCtx(t), `DELETE FROM mimas.recovery_mode`); err != nil {
		t.Fatal(err)
	}
	if signed, err := recovery.PendingAdvance(testCtx(t), app, "00000000-0000-4000-8000-000000000001"); err != nil || signed != "" {
		t.Fatalf("pending after the mode: %q %v", signed, err)
	}
	// A later restore does not hand out the advance of this one.
	if _, err := owner.Exec(testCtx(t), `INSERT INTO mimas.recovery_mode (restore_id, backup_sha256, backup_created_at)
		VALUES (gen_random_uuid(), repeat('ab', 32), now())`); err != nil {
		t.Fatal(err)
	}
	if signed, err := recovery.PendingAdvance(testCtx(t), app, "00000000-0000-4000-8000-000000000001"); err != nil || signed != "" {
		t.Fatalf("pending in a later restore: %q %v", signed, err)
	}
}
