package auth

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/dbtest"
	"github.com/1mishots/mimas/panel/internal/schema"
)

// ADR-0023 п.6–12, 16 (A2 step 4): TOTP for every role.

// stepClock is the TOTP clock of the tests of this package: every code a
// test makes moves it one step on, so one account can use several codes in
// a row (each is accepted once). Session times keep the database clock.
type stepClock struct {
	mu     sync.Mutex
	offset time.Duration
}

var totpClock = &stepClock{}

func (c *stepClock) now(context.Context) (time.Time, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	return time.Now().Add(c.offset), nil
}

func (c *stepClock) next() int64 {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.offset += totpPeriod * time.Second
	return time.Now().Add(c.offset).Unix() / totpPeriod
}

func (c *stepClock) step() int64 {
	t, _ := c.now(context.Background())
	return t.Unix() / totpPeriod
}

func seedOf(t *testing.T, key string) []byte {
	t.Helper()
	seed, err := seedEncoding.DecodeString(key)
	if err != nil {
		t.Fatal(err)
	}
	return seed
}

// codeOf is a fresh code of the key: the clock moves one step first.
func codeOf(t *testing.T, key string) string {
	t.Helper()
	return totpCode(seedOf(t, key), totpClock.next())
}

func authed(t *testing.T, s *Service, token string) Principal {
	t.Helper()
	p, err := s.Authenticate(testCtx(t), token)
	if err != nil {
		t.Fatal(err)
	}
	return p
}

// roomy is a service whose login counters do not get in the way of a test
// of something else (the throttle has its own tests).
func roomy(t *testing.T) (*Service, *pgxpool.Pool) {
	t.Helper()
	policy := DefaultPolicy()
	policy.MaxFailures = 100
	app, _ := migratedPools(t)
	return newTestService(t, app, policy), app
}

// enable enables TOTP in the restricted session token and returns the full
// session, the key and the recovery codes.
func enable(t *testing.T, s *Service, username, token string) (Session, string) {
	t.Helper()
	session, key, _ := enableWithCodes(t, s, token)
	return session, key
}

func enableWithCodes(t *testing.T, s *Service, token string) (Session, string, []string) {
	t.Helper()
	p := authed(t, s, token)
	e, err := s.StartEnrollment(testCtx(t), p)
	if err != nil {
		t.Fatal(err)
	}
	result, err := s.ConfirmEnrollment(testCtx(t), p, codeOf(t, e.Key))
	if err != nil || result.Session == nil {
		t.Fatalf("enable: %+v %v", result, err)
	}
	return *result.Session, e.Key, result.RecoveryCodes
}

// enabledAdmin sets the service up and enables the first administrator's TOTP.
func enabledAdmin(t *testing.T, s *Service) (Session, string) {
	t.Helper()
	setUp(t, s)
	first, err := s.Login(testCtx(t), "admin", password)
	if err != nil {
		t.Fatal(err)
	}
	return enable(t, s, "admin", first.Token)
}

// waiting is the password step of an account with TOTP.
func waiting(t *testing.T, s *Service, username string) Principal {
	t.Helper()
	session, err := s.Login(testCtx(t), username, password)
	if err != nil || session.Stage != StageSecondFactor {
		t.Fatalf("password step: %+v %v", session, err)
	}
	return authed(t, s, session.Token)
}

func fullLogin(t *testing.T, s *Service, username, key string) (Session, Principal) {
	t.Helper()
	session, err := s.SecondFactor(testCtx(t), waiting(t, s, username), codeOf(t, key), "")
	if err != nil || session.Stage != StageFull {
		t.Fatalf("second factor: %+v %v", session, err)
	}
	return session, authed(t, s, session.Token)
}

// п.10–11: an account without TOTP gets only an enrollment session; with
// TOTP the password gives a five-minute session that waits for the code,
// and only the code gives a full session (a new token; the old one ends).
func TestNoFullSessionWithoutTheSecondFactor(t *testing.T) {
	s, pool := fixture(t)
	setUp(t, s)
	first, err := s.Login(testCtx(t), "admin", password)
	if err != nil {
		t.Fatal(err)
	}
	if p := authed(t, s, first.Token); p.Stage != StageEnrollment {
		t.Fatalf("an account without TOTP: %s", p.Stage)
	}
	_, key := enable(t, s, "admin", first.Token)
	if _, err := s.Authenticate(testCtx(t), first.Token); !errors.Is(err, ErrUnauthenticated) {
		t.Fatalf("the enrollment session after enabling: %v", err)
	}
	p := waiting(t, s, "admin")
	var ttl time.Duration
	var seconds float64
	if err := pool.QueryRow(testCtx(t), `SELECT extract(epoch FROM expires_at - created_at) FROM mimas.admin_sessions WHERE id = $1`,
		p.CredentialID).Scan(&seconds); err != nil {
		t.Fatal(err)
	}
	if ttl = time.Duration(seconds * float64(time.Second)); ttl < 299*time.Second || ttl > 301*time.Second {
		t.Fatalf("the password step lasts %v, want 5m", ttl)
	}
	session, err := s.SecondFactor(testCtx(t), p, codeOf(t, key), "")
	if err != nil || session.Stage != StageFull || session.Token == "" {
		t.Fatalf("second factor: %+v %v", session, err)
	}
	if _, err := s.SecondFactor(testCtx(t), p, codeOf(t, key), ""); !errors.Is(err, ErrUnauthenticated) {
		t.Fatalf("the spent password step again: %v", err)
	}
	// An expired password step gives nothing.
	late := waiting(t, s, "admin")
	if _, err := pool.Exec(testCtx(t), `UPDATE mimas.admin_sessions SET created_at = now() - interval '6 minutes', expires_at = now() - interval '1 second' WHERE id = $1`, late.CredentialID); err != nil {
		t.Fatal(err)
	}
	if _, err := s.SecondFactor(testCtx(t), late, codeOf(t, key), ""); !errors.Is(err, ErrUnauthenticated) {
		t.Fatalf("an expired password step: %v", err)
	}
}

// п.8: the seed is shown once, stored only under the DEK totp-seed, and a
// new enrollment replaces a pending one; it is enabled only by a right code.
func TestTheSeedIsShownOnceAndStoredEncrypted(t *testing.T) {
	app, owner := migratedPools(t)
	s := newTestService(t, app, DefaultPolicy())
	setUp(t, s)
	first, err := s.Login(testCtx(t), "admin", password)
	if err != nil {
		t.Fatal(err)
	}
	p := authed(t, s, first.Token)
	old, err := s.StartEnrollment(testCtx(t), p)
	if err != nil {
		t.Fatal(err)
	}
	e, err := s.StartEnrollment(testCtx(t), p)
	if err != nil || e.Key == old.Key || !strings.Contains(e.URI, "secret="+e.Key) || time.Until(e.ExpiresAt) < 14*time.Minute {
		t.Fatalf("enrollment: %+v %v", e, err)
	}
	seed := seedOf(t, e.Key)
	var id string
	var stored []byte
	if err := owner.QueryRow(testCtx(t), `SELECT id::text, seed FROM mimas.admin_totp`).Scan(&id, &stored); err != nil {
		t.Fatalf("one pending seed: %v", err)
	}
	if bytes.Contains(stored, seed) || bytes.Contains(stored, []byte(e.Key)) || len(stored) < 16+12+len(seed)+16 {
		t.Fatal("the stored seed is not a ciphertext")
	}
	plain, err := s.secrets.Decrypt(testCtx(t), seedLocation(id), stored)
	if err != nil || !bytes.Equal(plain, seed) {
		t.Fatalf("decrypt under totp-seed: %v", err)
	}
	if _, err := s.ConfirmEnrollment(testCtx(t), p, totpCode(seedOf(t, old.Key), totpClock.next())); !errors.Is(err, ErrInvalidCode) {
		t.Fatalf("a code of the replaced pending seed: %v", err)
	}
	if _, err := s.ConfirmEnrollment(testCtx(t), p, "000000x"); !errors.Is(err, ErrInvalidCode) {
		t.Fatalf("a malformed code: %v", err)
	}
	var enabled bool
	if enabled, _, _ = s.TOTPStatus(testCtx(t), p); enabled {
		t.Fatal("enabled by a wrong code")
	}
	result, err := s.ConfirmEnrollment(testCtx(t), p, codeOf(t, e.Key))
	if err != nil || len(result.RecoveryCodes) != 10 {
		t.Fatalf("confirm: %v", err)
	}
	full := authed(t, s, result.Session.Token)
	if enabled, left, err := s.TOTPStatus(testCtx(t), full); !enabled || left != 10 || err != nil {
		t.Fatalf("status: %v %d %v", enabled, left, err)
	}
	// Nothing in the audit log or the stored digests reveals a secret.
	var log string
	if err := owner.QueryRow(testCtx(t), `SELECT coalesce(json_agg(e), '[]')::text FROM mimas.audit_events e`).Scan(&log); err != nil {
		t.Fatal(err)
	}
	for _, secret := range append([]string{e.Key, old.Key, string(seed)}, result.RecoveryCodes...) {
		if strings.Contains(log, secret) {
			t.Fatalf("the audit log holds a secret")
		}
	}
	rows, err := owner.Query(testCtx(t), `SELECT code_hash FROM mimas.admin_recovery_codes`)
	if err != nil {
		t.Fatal(err)
	}
	hashes, err := pgx.CollectRows(rows, pgx.RowTo[[]byte])
	if err != nil || len(hashes) != 10 {
		t.Fatalf("%d hashes %v", len(hashes), err)
	}
	for _, code := range result.RecoveryCodes {
		want, _ := recoveryDigest(code)
		found := false
		for _, h := range hashes {
			found = found || bytes.Equal(h, want)
			if bytes.Contains(h, []byte(code)) {
				t.Fatal("a stored recovery code")
			}
		}
		if !found {
			t.Fatalf("no digest of %s", code)
		}
	}
}

// п.7: a code is accepted once, whatever it is used for: a login, another
// login, a confirmation. Out of the window or of another account it is
// refused.
func TestACodeIsAcceptedOnceAndOnlyInItsWindow(t *testing.T) {
	s, _ := roomy(t)
	_, key := enabledAdmin(t, s)
	if _, err := s.CreateAdmin(testCtx(t), "other", password, RoleOperator); err != nil {
		t.Fatal(err)
	}
	otherFirst, err := s.Login(testCtx(t), "other", password)
	if err != nil {
		t.Fatal(err)
	}
	_, otherKey := enable(t, s, "other", otherFirst.Token)

	code := codeOf(t, key)
	full, err := s.SecondFactor(testCtx(t), waiting(t, s, "admin"), code, "")
	if err != nil {
		t.Fatal(err)
	}
	p := authed(t, s, full.Token)
	if _, err := s.SecondFactor(testCtx(t), waiting(t, s, "admin"), code, ""); !errors.Is(err, ErrInvalidCode) {
		t.Fatalf("the same code for a second login: %v", err)
	}
	if _, err := s.Confirm(testCtx(t), p, code); !errors.Is(err, ErrInvalidCode) {
		t.Fatalf("the same code for a confirmation: %v", err)
	}
	totpClock.next() // the last accepted step is now two steps back
	now := totpClock.next()
	seed := seedOf(t, key)
	for _, step := range []int64{now - 2, now + 2, now - 40} {
		if _, err := s.Confirm(testCtx(t), p, totpCode(seed, step)); !errors.Is(err, ErrInvalidCode) {
			t.Fatalf("a code %d steps away: %v", step-now, err)
		}
	}
	if _, err := s.Confirm(testCtx(t), p, totpCode(seedOf(t, otherKey), now)); !errors.Is(err, ErrInvalidCode) {
		t.Fatalf("a code of another account: %v", err)
	}
	// One step back is still the window, but not before the last used step.
	if _, err := s.Confirm(testCtx(t), p, totpCode(seed, now-1)); err != nil {
		t.Fatalf("a code one step back: %v", err)
	}
	if _, err := s.Confirm(testCtx(t), p, totpCode(seed, now-1)); !errors.Is(err, ErrInvalidCode) {
		t.Fatalf("one step back again: %v", err)
	}
	if _, err := s.Confirm(testCtx(t), p, totpCode(seed, now+1)); err != nil {
		t.Fatalf("a code one step forward: %v", err)
	}
	if _, err := s.Confirm(testCtx(t), p, totpCode(seed, now)); !errors.Is(err, ErrInvalidCode) {
		t.Fatalf("a code older than the last accepted one: %v", err)
	}
}

// п.7: of parallel requests with one code exactly one passes — logins and
// confirmations alike — and the code is spent for all of them.
func TestParallelRequestsWithOneCodePassOnce(t *testing.T) {
	s, app := roomy(t) // the requests are refused for the code, not for the count
	_, key := enabledAdmin(t, s)
	const n = 6
	var steps []Principal
	var fulls []Principal
	for range n {
		steps = append(steps, waiting(t, s, "admin"))
		_, p := fullLogin(t, s, "admin", key)
		fulls = append(fulls, p)
	}
	for name, use := range map[string]func(i int, code string) error{
		"login": func(i int, code string) error { _, err := s.SecondFactor(testCtx(t), steps[i], code, ""); return err },
		"confirmation": func(i int, code string) error {
			_, err := s.Confirm(testCtx(t), fulls[i], code)
			return err
		},
	} {
		code := codeOf(t, key)
		errs := make([]error, n)
		var wg sync.WaitGroup
		start := make(chan struct{})
		for i := range n {
			wg.Add(1)
			go func() {
				defer wg.Done()
				<-start
				errs[i] = use(i, code)
			}()
		}
		close(start)
		wg.Wait()
		passed := 0
		for _, err := range errs {
			switch {
			case err == nil:
				passed++
			case !errors.Is(err, ErrInvalidCode):
				t.Fatalf("%s: %v", name, err)
			}
		}
		if passed != 1 {
			t.Fatalf("%s: %d of %d parallel uses of one code passed", name, passed, n)
		}
	}
	var confirmed int
	if err := app.QueryRow(testCtx(t), `SELECT count(*) FROM mimas.admin_sessions WHERE confirmed_until > now()`).Scan(&confirmed); err != nil || confirmed != 1 {
		t.Fatalf("%d confirmed sessions %v", confirmed, err)
	}
}

// п.11: wrong codes count with wrong passwords: five failures in the window
// close the login under the name, for passwords and codes alike. A right
// password does not reset the count while the code is missing; a right code
// does.
func TestWrongCodesCountLikeWrongPasswords(t *testing.T) {
	s, pool := fixture(t)
	_, key := enabledAdmin(t, s)
	_, full := fullLogin(t, s, "admin", key) // a right code: the count starts again
	p := waiting(t, s, "admin")              // 1: a right password of an account with TOTP still counts
	for i := range 3 {                       // 2-4
		if _, err := s.SecondFactor(testCtx(t), p, wrongCode(t, key), ""); !errors.Is(err, ErrInvalidCode) {
			t.Fatalf("wrong code %d: %v", i, err)
		}
	}
	q := waiting(t, s, "admin") // 5
	var locked *LockedError
	if _, err := s.SecondFactor(testCtx(t), q, codeOf(t, key), ""); !errors.As(err, &locked) {
		t.Fatalf("a sixth attempt, even with the right code: %v", err)
	}
	if _, err := s.Login(testCtx(t), "admin", password); !errors.As(err, &locked) {
		t.Fatalf("the password while locked: %v", err)
	}
	if _, err := s.Confirm(testCtx(t), full, codeOf(t, key)); !errors.As(err, &locked) {
		t.Fatalf("a confirmation while locked: %v", err)
	}
	var failures int
	if err := pool.QueryRow(testCtx(t), `SELECT count(*) FROM mimas.audit_events WHERE action = 'login.failed' AND outcome = 'invalid_second_factor'`).Scan(&failures); err != nil || failures != 3 {
		t.Fatalf("%d audited wrong codes %v", failures, err)
	}

	// A right code clears the count: 4 attempts, then logins of 2 each.
	t2, _ := fixture(t)
	_, key2 := enabledAdmin(t, t2)
	r := waiting(t, t2, "admin")
	for range 2 {
		if _, err := t2.SecondFactor(testCtx(t), r, wrongCode(t, key2), ""); !errors.Is(err, ErrInvalidCode) {
			t.Fatal(err)
		}
	}
	if _, err := t2.SecondFactor(testCtx(t), r, codeOf(t, key2), ""); err != nil {
		t.Fatal(err)
	}
	for range 3 {
		fullLogin(t, t2, "admin", key2)
	}
}

// wrongCode is a code that matches no step of the window.
func wrongCode(t *testing.T, key string) string {
	t.Helper()
	seed, now := seedOf(t, key), totpClock.step()
	for _, c := range []string{"000000", "111111", "222222"} {
		if _, ok := matchStep(seed, c, now); !ok {
			return c
		}
	}
	t.Fatal("no wrong code")
	return ""
}

// п.9: a recovery code works once and gives only a recovery session, which
// may enroll a new seed; the new seed replaces the old one and the old
// recovery codes, and every other session of the account ends.
func TestARecoveryCodeWorksOnceAndOnlyEnrolls(t *testing.T) {
	s, pool := roomy(t)
	setUp(t, s)
	first, err := s.Login(testCtx(t), "admin", password)
	if err != nil {
		t.Fatal(err)
	}
	_, oldKey, codes := enableWithCodes(t, s, first.Token)
	_, other := fullLogin(t, s, "admin", oldKey)

	typed := strings.ToUpper(strings.ReplaceAll(codes[3], "-", " "))
	w := waiting(t, s, "admin")
	recovery, err := s.SecondFactor(testCtx(t), w, "", typed)
	if err != nil || recovery.Stage != StageRecovery {
		t.Fatalf("recovery code: %+v %v", recovery, err)
	}
	// The waiting session is spent: a parallel request with it and a right
	// TOTP code gets nothing more.
	if _, err := s.SecondFactor(testCtx(t), w, codeOf(t, oldKey), ""); !errors.Is(err, ErrUnauthenticated) {
		t.Fatalf("a spent waiting session with a right code: %v", err)
	}
	if _, err := s.SecondFactor(testCtx(t), waiting(t, s, "admin"), "", codes[3]); !errors.Is(err, ErrInvalidCode) {
		t.Fatalf("the same recovery code again: %v", err)
	}
	if _, err := s.SecondFactor(testCtx(t), waiting(t, s, "admin"), "", "aaaa-bbbb-cccc-dddd"); !errors.Is(err, ErrInvalidCode) {
		t.Fatalf("an unknown recovery code: %v", err)
	}
	r := authed(t, s, recovery.Token)
	if _, err := s.Confirm(testCtx(t), r, codeOf(t, oldKey)); !errors.Is(err, ErrForbidden) {
		t.Fatalf("a recovery session confirms: %v", err)
	}
	e, err := s.StartEnrollment(testCtx(t), r)
	if err != nil {
		t.Fatal(err)
	}
	result, err := s.ConfirmEnrollment(testCtx(t), r, codeOf(t, e.Key))
	if err != nil || result.Session == nil || result.Session.Stage != StageFull {
		t.Fatalf("enroll after recovery: %+v %v", result, err)
	}
	if _, err := s.Authenticate(testCtx(t), recovery.Token); !errors.Is(err, ErrUnauthenticated) {
		t.Fatalf("the recovery session after enrolling: %v", err)
	}
	var live bool
	if err := pool.QueryRow(testCtx(t), `SELECT revoked_at IS NULL FROM mimas.admin_sessions WHERE id = $1`, other.CredentialID).Scan(&live); err != nil || live {
		t.Fatalf("another session after a new seed: live %v %v", live, err)
	}
	if _, err := s.SecondFactor(testCtx(t), waiting(t, s, "admin"), codeOf(t, oldKey), ""); !errors.Is(err, ErrInvalidCode) {
		t.Fatalf("a code of the old seed: %v", err)
	}
	if _, err := s.SecondFactor(testCtx(t), waiting(t, s, "admin"), "", codes[4]); !errors.Is(err, ErrInvalidCode) {
		t.Fatalf("an old recovery code after a new set: %v", err)
	}
	if _, err := s.SecondFactor(testCtx(t), waiting(t, s, "admin"), "", result.RecoveryCodes[0]); err != nil {
		t.Fatalf("a new recovery code: %v", err)
	}
	var used int
	if err := pool.QueryRow(testCtx(t), `SELECT count(*) FROM mimas.audit_events WHERE action = 'totp.recovery_code.use'`).Scan(&used); err != nil || used != 2 {
		t.Fatalf("%d audited recovery codes %v", used, err)
	}
}

// Only a recovery code or a confirmed full session replaces a seed: an
// enrollment session issued while the account had no TOTP cannot, once
// another session enabled it.
func TestAnEnrollmentSessionCannotReplaceASeed(t *testing.T) {
	s, pool := fixture(t)
	setUp(t, s)
	a, err := s.Login(testCtx(t), "admin", password)
	if err != nil {
		t.Fatal(err)
	}
	stale := authed(t, s, a.Token)
	b, err := s.Login(testCtx(t), "admin", password)
	if err != nil {
		t.Fatal(err)
	}
	_, key := enable(t, s, "admin", b.Token)
	if _, err := s.StartEnrollment(testCtx(t), stale); !errors.Is(err, ErrTOTPEnabled) {
		t.Fatalf("an enrollment session starts a new seed: %v", err)
	}
	var before string
	if err := pool.QueryRow(testCtx(t), `SELECT id::text FROM mimas.admin_totp WHERE confirmed_at IS NOT NULL`).Scan(&before); err != nil {
		t.Fatal(err)
	}
	// Even with a pending seed made some other way, it cannot confirm it.
	_, full := fullLogin(t, s, "admin", key)
	e, err := s.StartEnrollment(testCtx(t), full)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := s.ConfirmEnrollment(testCtx(t), stale, codeOf(t, e.Key)); !errors.Is(err, ErrTOTPEnabled) {
		t.Fatalf("an enrollment session replaces the seed: %v", err)
	}
	var after string
	if err := pool.QueryRow(testCtx(t), `SELECT id::text FROM mimas.admin_totp WHERE confirmed_at IS NOT NULL`).Scan(&after); err != nil || after != before {
		t.Fatalf("the seed changed: %v", err)
	}
	// A pending seed expires.
	if _, err := pool.Exec(testCtx(t), `UPDATE mimas.admin_totp SET created_at = now() - interval '16 minutes' WHERE confirmed_at IS NULL`); err != nil {
		t.Fatal(err)
	}
	if _, err := s.ConfirmEnrollment(testCtx(t), full, codeOf(t, e.Key)); !errors.Is(err, ErrNoEnrollment) {
		t.Fatalf("an expired pending seed: %v", err)
	}
}

// п.16, В15-а: a confirmation is for the session that made it and lasts
// five minutes; another session of the account, a restricted session and
// an API token never hold one.
func TestAConfirmationIsForItsSessionAndLastsFiveMinutes(t *testing.T) {
	s, pool := fixture(t)
	_, key := enabledAdmin(t, s)
	_, one := fullLogin(t, s, "admin", key)
	_, two := fullLogin(t, s, "admin", key)
	if ok, err := s.Confirmed(testCtx(t), one); ok || err != nil {
		t.Fatalf("confirmed before a code: %v %v", ok, err)
	}
	until, err := s.Confirm(testCtx(t), one, codeOf(t, key))
	if err != nil {
		t.Fatal(err)
	}
	if d := time.Until(until); d < 4*time.Minute || d > 6*time.Minute {
		t.Fatalf("confirmation for %v, want 5m", d)
	}
	if ok, err := s.Confirmed(testCtx(t), one); !ok || err != nil {
		t.Fatalf("the confirmed session: %v %v", ok, err)
	}
	for name, p := range map[string]Principal{"the other session": two, "a password step": waiting(t, s, "admin"),
		"an API token": {Kind: KindAPI, CredentialID: one.CredentialID}, "a forged stage": {Kind: KindSession, Stage: StageRecovery, CredentialID: one.CredentialID}} {
		if ok, err := s.Confirmed(testCtx(t), p); ok || err != nil {
			t.Fatalf("%s holds the confirmation: %v %v", name, ok, err)
		}
	}
	if _, err := pool.Exec(testCtx(t), `UPDATE mimas.admin_sessions SET confirmed_until = now() - interval '1 second' WHERE id = $1`, one.CredentialID); err != nil {
		t.Fatal(err)
	}
	if ok, _ := s.Confirmed(testCtx(t), one); ok {
		t.Fatal("a confirmation after its five minutes")
	}
	if _, err := s.Confirm(testCtx(t), one, codeOf(t, key)); err != nil {
		t.Fatal(err)
	}
	if err := s.Logout(testCtx(t), one); err != nil {
		t.Fatal(err)
	}
	if ok, _ := s.Confirmed(testCtx(t), one); ok {
		t.Fatal("a confirmation of an ended session")
	}
}

// п.12: TOTP goes off only with the password and a current code, never for
// the last active administrator; then every session of the account ends
// and the next login enrolls again.
func TestTurningTOTPOff(t *testing.T) {
	s, pool := fixture(t)
	_, key := enabledAdmin(t, s)
	_, p := fullLogin(t, s, "admin", key)
	if err := s.DisableTOTP(testCtx(t), p, password, codeOf(t, key)); !errors.Is(err, ErrTOTPRequired) {
		t.Fatalf("the last administrator: %v", err)
	}
	if _, err := s.CreateAdmin(testCtx(t), "second", password, RoleAdministrator); err != nil {
		t.Fatal(err)
	}
	if err := s.DisableTOTP(testCtx(t), p, "a wrong password, long enough", codeOf(t, key)); !errors.Is(err, ErrInvalidCredentials) {
		t.Fatalf("a wrong password: %v", err)
	}
	if err := s.DisableTOTP(testCtx(t), p, password, wrongCode(t, key)); !errors.Is(err, ErrInvalidCode) {
		t.Fatalf("a wrong code: %v", err)
	}
	if err := s.DisableTOTP(testCtx(t), p, password, codeOf(t, key)); err != nil {
		t.Fatal(err)
	}
	var seeds, codes, live int
	if err := pool.QueryRow(testCtx(t), `SELECT (SELECT count(*) FROM mimas.admin_totp), (SELECT count(*) FROM mimas.admin_recovery_codes),
		(SELECT count(*) FROM mimas.admin_sessions WHERE revoked_at IS NULL)`).Scan(&seeds, &codes, &live); err != nil || seeds+codes+live != 0 {
		t.Fatalf("after turning off: %d seeds %d codes %d sessions %v", seeds, codes, live, err)
	}
	if session, err := s.Login(testCtx(t), "admin", password); err != nil || session.Stage != StageEnrollment {
		t.Fatalf("the next login: %+v %v", session, err)
	}
}

// A change of the account during the second factor wins: a disabled
// account gets no full session from a password step issued before.
func TestADisabledAccountCannotFinishItsLogin(t *testing.T) {
	s, pool := fixture(t)
	enabledAdmin(t, s)
	second, err := s.CreateAdmin(testCtx(t), "second", password, RoleAdministrator)
	if err != nil {
		t.Fatal(err)
	}
	first, err := s.Login(testCtx(t), "second", password)
	if err != nil {
		t.Fatal(err)
	}
	_, secondKey := enable(t, s, "second", first.Token)
	// The account is checked itself, not only through its revoked sessions.
	p := waiting(t, s, "second")
	if _, err := pool.Exec(testCtx(t), `UPDATE mimas.admins SET disabled_at = now() WHERE username = 'second'`); err != nil {
		t.Fatal(err)
	}
	if _, err := s.SecondFactor(testCtx(t), p, codeOf(t, secondKey), ""); !errors.Is(err, ErrUnauthenticated) {
		t.Fatalf("a disabled account with a live waiting session finishes its login: %v", err)
	}
	if _, err := pool.Exec(testCtx(t), `UPDATE mimas.admins SET disabled_at = NULL WHERE username = 'second'`); err != nil {
		t.Fatal(err)
	}
	disabled := true
	if err := s.UpdateAdmin(testCtx(t), second.ID, AdminChange{Disabled: &disabled}); err != nil {
		t.Fatal(err)
	}
	if _, err := s.SecondFactor(testCtx(t), p, codeOf(t, secondKey), ""); !errors.Is(err, ErrUnauthenticated) {
		t.Fatalf("a disabled account finishes its login: %v", err)
	}
}

// tracer keeps every SQL statement and argument the panel sends.
type tracer struct {
	mu   sync.Mutex
	sent [][]byte
}

func (tr *tracer) TraceQueryStart(ctx context.Context, _ *pgx.Conn, data pgx.TraceQueryStartData) context.Context {
	tr.mu.Lock()
	defer tr.mu.Unlock()
	tr.sent = append(tr.sent, []byte(data.SQL))
	for _, arg := range data.Args {
		raw, _ := json.Marshal(arg)
		tr.sent = append(tr.sent, raw)
		if b, ok := arg.([]byte); ok {
			tr.sent = append(tr.sent, b)
		}
	}
	return ctx
}

func (tr *tracer) TraceQueryEnd(context.Context, *pgx.Conn, pgx.TraceQueryEndData) {}

// Neither the seed (raw or as its key), nor a TOTP code, nor a recovery
// code ever reaches SQL: the seed is encrypted in Go, codes are checked in
// Go and only their step or their SHA-256 is sent.
func TestNoTOTPSecretReachesSQL(t *testing.T) {
	database := dbtest.Fresh(t)
	if _, err := schema.Migrate(testCtx(t), database.OwnerURL); err != nil {
		t.Fatal(err)
	}
	config, err := pgxpool.ParseConfig(database.AppURL)
	if err != nil {
		t.Fatal(err)
	}
	tr := &tracer{}
	config.ConnConfig.Tracer = tr
	pool, err := pgxpool.NewWithConfig(testCtx(t), config)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(pool.Close)
	s := newTestService(t, pool, DefaultPolicy())
	setUp(t, s)
	first, err := s.Login(testCtx(t), "admin", password)
	if err != nil {
		t.Fatal(err)
	}
	_, key, codes := enableWithCodes(t, s, first.Token)
	var used []string
	code := codeOf(t, key)
	used = append(used, code)
	full, err := s.SecondFactor(testCtx(t), waiting(t, s, "admin"), code, "")
	if err != nil {
		t.Fatal(err)
	}
	code = codeOf(t, key)
	used = append(used, code)
	if _, err := s.Confirm(testCtx(t), authed(t, s, full.Token), code); err != nil {
		t.Fatal(err)
	}
	if _, err := s.SecondFactor(testCtx(t), waiting(t, s, "admin"), "", codes[0]); err != nil {
		t.Fatal(err)
	}
	seed := seedOf(t, key)
	tr.mu.Lock()
	defer tr.mu.Unlock()
	for _, sent := range tr.sent {
		if bytes.Contains(sent, seed) || bytes.Contains(sent, []byte(key)) {
			t.Fatalf("the seed reached SQL: %s", sent)
		}
		for _, c := range codes {
			raw, _ := seedEncoding.DecodeString(strings.ToUpper(strings.ReplaceAll(c, "-", "")))
			if bytes.Contains(sent, []byte(c)) || bytes.Contains(sent, raw) {
				t.Fatalf("a recovery code reached SQL: %s", sent)
			}
		}
		for _, c := range used {
			if bytes.Equal(sent, []byte(c)) || bytes.Equal(sent, []byte(`"`+c+`"`)) || bytes.Contains(sent, []byte("'"+c+"'")) {
				t.Fatalf("a TOTP code reached SQL: %s", sent)
			}
		}
	}
}
