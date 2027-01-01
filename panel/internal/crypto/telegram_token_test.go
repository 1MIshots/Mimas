package crypto

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"regexp"
	"strings"
	"testing"

	"github.com/1mishots/mimas/panel/internal/keypurpose"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
)

// Pure adapter tests: a recording pgx-shaped store executes no SQL. The fake
// registry uses actual envelope routines on synthetic, in-memory keys.
const telegramTokenOne = "1000:synthetic_FIRST_Token_for_unit_tests"
const telegramTokenTwo = "1000:synthetic_SECOND_Token_for_unit_tests"
const telegramTokenWrongRow = "32345678-1234-4234-8234-123456789abc"
const telegramTokenKeyID = "42345678-1234-4234-8234-123456789abc"
const telegramTokenOtherKeyID = "52345678-1234-4234-8234-123456789abc"
const telegramTokenNextKeyID = "62345678-1234-4234-8234-123456789abc"

var telegramGeneratedUUID = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$`)

type telegramTokenTestCall struct {
	sql  string
	args []any
}

type telegramTokenTestRow func(...any) error

func (r telegramTokenTestRow) Scan(dest ...any) error { return r(dest...) }

type telegramTokenTestDB struct {
	id                    string
	revision              int64
	envelope              []byte
	execs, queries        []telegramTokenTestCall
	execError, queryError error
	badAffected           bool
}

func telegramTokenCapture(sql string, args []any) telegramTokenTestCall {
	copies := make([]any, len(args))
	for i, arg := range args {
		if b, ok := arg.([]byte); ok {
			copies[i] = bytes.Clone(b)
		} else {
			copies[i] = arg
		}
	}
	return telegramTokenTestCall{strings.Join(strings.Fields(strings.ToLower(sql)), " "), copies}
}

func (db *telegramTokenTestDB) Exec(_ context.Context, sql string, args ...any) (pgconn.CommandTag, error) {
	call := telegramTokenCapture(sql, args)
	db.execs = append(db.execs, call)
	if db.execError != nil {
		return pgconn.CommandTag{}, db.execError
	}
	if db.badAffected {
		return pgconn.NewCommandTag("UPDATE 2"), nil
	}
	if strings.HasPrefix(call.sql, "insert into ") {
		if len(args) != 2 {
			return pgconn.CommandTag{}, errors.New("unexpected insert arguments")
		}
		id, iok := args[0].(string)
		envelope, eok := args[1].([]byte)
		if !iok || !eok {
			return pgconn.CommandTag{}, errors.New("unexpected insert parameters")
		}
		if db.id != "" {
			return pgconn.NewCommandTag("INSERT 0 0"), nil
		}
		db.id, db.revision, db.envelope = id, 1, bytes.Clone(envelope)
		return pgconn.NewCommandTag("INSERT 0 1"), nil
	}
	if strings.HasPrefix(call.sql, "update ") {
		if len(args) != 3 {
			return pgconn.CommandTag{}, errors.New("unexpected update arguments")
		}
		envelope, eok := args[0].([]byte)
		id, iok := args[1].(string)
		revision, rok := args[2].(int64)
		if !iok || !eok || !rok {
			return pgconn.CommandTag{}, errors.New("unexpected update parameters")
		}
		if db.id == "" || id != db.id || revision != db.revision {
			return pgconn.NewCommandTag("UPDATE 0"), nil
		}
		db.revision++
		db.envelope = bytes.Clone(envelope)
		return pgconn.NewCommandTag("UPDATE 1"), nil
	}
	return pgconn.CommandTag{}, errors.New("unexpected query type")
}

func (db *telegramTokenTestDB) QueryRow(_ context.Context, sql string, args ...any) pgx.Row {
	call := telegramTokenCapture(sql, args)
	db.queries = append(db.queries, call)
	return telegramTokenTestRow(func(dest ...any) error {
		if db.queryError != nil {
			return db.queryError
		}
		if db.id == "" {
			return pgx.ErrNoRows
		}
		switch len(dest) {
		case 1:
			if len(args) != 2 || args[0] != db.id || args[1] != db.revision {
				return pgx.ErrNoRows
			}
			out, ok := dest[0].(*[]byte)
			if !ok {
				return errors.New("unexpected envelope destination")
			}
			*out = bytes.Clone(db.envelope)
		case 2:
			id, iok := dest[0].(*string)
			rev, rok := dest[1].(*int64)
			if !iok || !rok || len(args) != 0 {
				return errors.New("unexpected reference destination")
			}
			*id, *rev = db.id, db.revision
		default:
			return errors.New("unexpected scan shape")
		}
		return nil
	})
}

type telegramTokenTestCipher struct {
	keys                       []dataKey
	encrypts, decrypts         []Location
	encryptError, decryptError error
}

func (c *telegramTokenTestCipher) Encrypt(_ context.Context, where Location, plain []byte) ([]byte, error) {
	c.encrypts = append(c.encrypts, where)
	if c.encryptError != nil {
		return nil, c.encryptError
	}
	key, err := activeKey(c.keys, where.Purpose)
	if err != nil {
		return nil, err
	}
	return seal(key.key, key.id, where, plain)
}
func (c *telegramTokenTestCipher) Decrypt(_ context.Context, where Location, encrypted []byte) ([]byte, error) {
	c.decrypts = append(c.decrypts, where)
	if c.decryptError != nil {
		return nil, c.decryptError
	}
	return decryptValue(c.keys, where, encrypted)
}

func telegramTokenFixture(t *testing.T) (*TelegramTokenStore, *telegramTokenTestDB, *telegramTokenTestCipher) {
	t.Helper()
	db := &telegramTokenTestDB{}
	keys := &telegramTokenTestCipher{keys: []dataKey{
		{id: telegramTokenKeyID, purpose: keypurpose.BackupTelegramToken, version: 1, active: true, key: testKey(t)},
		{id: telegramTokenOtherKeyID, purpose: "integration-secret", version: 1, active: true, key: testKey(t)},
	}}
	store, err := newTelegramTokenStore(db, keys)
	if err != nil {
		t.Fatal(err)
	}
	return store, db, keys
}

func telegramTokenRefCreate(t *testing.T, s *TelegramTokenStore, token string) TelegramTokenRef {
	t.Helper()
	input := []byte(token)
	ref, err := s.Create(t.Context(), input)
	if err != nil {
		t.Fatal(err)
	}
	if string(input) != token {
		t.Fatal("write modified caller-owned token")
	}
	return ref
}

func telegramTokenWantPlain(t *testing.T, s *TelegramTokenStore, ref TelegramTokenRef, want string) {
	t.Helper()
	calls := 0
	var borrowed []byte
	if err := s.WithToken(t.Context(), ref, func(v []byte) error {
		calls++
		borrowed = v
		if !bytes.Equal(v, []byte(want)) {
			t.Error("worker did not receive the expected token")
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	if calls != 1 || len(borrowed) != len(want) {
		t.Fatal("token did not reach exactly one worker callback")
	}
	if !bytes.Equal(borrowed, make([]byte, len(borrowed))) {
		t.Fatal("transient work buffer not cleared")
	}
}

func telegramTokenAssertRedacted(t *testing.T, err error, want error) {
	t.Helper()
	if err == nil || want != nil && !errors.Is(err, want) {
		t.Fatalf("expected safe sentinel %v, got %v", want, err)
	}
	for _, rendered := range []string{err.Error(), fmt.Sprintf("%v", err), fmt.Sprintf("%+v", err), fmt.Sprintf("%#v", err)} {
		for _, marker := range []string{telegramTokenOne, telegramTokenTwo, "api.telegram.org/bot", "/srv/private/"} {
			if strings.Contains(rendered, marker) {
				t.Fatal("credential or raw dependency diagnostic escaped")
			}
		}
	}
	if errors.Unwrap(err) != nil {
		t.Fatal("dependency/callback error reachable through Unwrap")
	}
}

func telegramTokenAssertNoStoragePlaintext(t *testing.T, db *telegramTokenTestDB) {
	t.Helper()
	for _, call := range append(append([]telegramTokenTestCall(nil), db.execs...), db.queries...) {
		for _, marker := range []string{telegramTokenOne, telegramTokenTwo} {
			if strings.Contains(call.sql, strings.ToLower(marker)) {
				t.Fatal("plaintext in SQL")
			}
			for _, arg := range call.args {
				switch v := arg.(type) {
				case string:
					if strings.Contains(v, marker) {
						t.Fatal("plaintext in SQL string argument")
					}
				case []byte:
					if bytes.Contains(v, []byte(marker)) {
						t.Fatal("plaintext in SQL byte argument")
					}
				}
			}
		}
	}
}

func TestTelegramTokenStoreCreateEncryptsBeforeSingleWriteAndReferenceIsPublic(t *testing.T) {
	store, db, cipher := telegramTokenFixture(t)
	ref := telegramTokenRefCreate(t, store, telegramTokenOne)
	if !telegramGeneratedUUID.MatchString(ref.ID) || ref.Revision != 1 {
		t.Fatal("missing canonical caller-generated V4 UUID or revision")
	}
	want := Location{Purpose: keypurpose.BackupTelegramToken, Table: "mimas.backup_telegram_tokens", Column: "token_envelope", RowID: ref.ID}
	if len(cipher.encrypts) != 1 || cipher.encrypts[0] != want || len(db.execs) != 1 || len(db.queries) != 0 {
		t.Fatal("create used wrong AAD or required multiple writes")
	}
	call := db.execs[0]
	if !strings.Contains(call.sql, "insert into mimas.backup_telegram_tokens") || !strings.Contains(call.sql, "on conflict") || len(call.args) != 2 || call.args[0] != ref.ID {
		t.Fatalf("wrong atomic insert contract: %s", call.sql)
	}
	if keyID, err := envelopeID(db.envelope); err != nil || keyID != telegramTokenKeyID || len(db.envelope) != 44+len(telegramTokenOne) {
		t.Fatal("inserted value is not the registered envelope for the dedicated DEK")
	}
	got, err := store.Reference(t.Context())
	if err != nil || got != ref {
		t.Fatalf("reference mismatch: %v", err)
	}
	if len(cipher.decrypts) != 0 || len(db.queries) != 1 || strings.Contains(db.queries[0].sql, "token_envelope") || len(db.queries[0].args) != 0 {
		t.Fatal("public reference loaded/decrypted the encrypted token")
	}
	data, err := json.Marshal(ref)
	if err != nil || bytes.Contains(data, []byte(telegramTokenOne)) || !bytes.Contains(data, []byte(ref.ID)) {
		t.Fatal("public reference serialization contains unexpected data")
	}
	for _, form := range []string{fmt.Sprintf("%v", store), fmt.Sprintf("%+v", store), fmt.Sprintf("%#v", store), fmt.Sprintf("%#v", ref)} {
		if strings.Contains(form, telegramTokenOne) {
			t.Fatal("formatted store or public reference reveals credential")
		}
	}
	telegramTokenWantPlain(t, store, ref, telegramTokenOne)
	if len(cipher.decrypts) != 1 || cipher.decrypts[0] != want {
		t.Fatal("open used wrong fixed AAD")
	}
	if query := db.queries[len(db.queries)-1]; !strings.Contains(query.sql, "select token_envelope") || len(query.args) != 2 || query.args[0] != ref.ID || query.args[1] != ref.Revision || !strings.Contains(strings.ReplaceAll(query.sql, " ", ""), "whereid=$1andrevision=$2") {
		t.Fatal("runtime secret resolution queried by wrong row")
	}
	telegramTokenAssertNoStoragePlaintext(t, db)
}

func TestTelegramTokenStoreRotateIsCASAndKeepsAADRowIdentity(t *testing.T) {
	store, db, cipher := telegramTokenFixture(t)
	ref := telegramTokenRefCreate(t, store, telegramTokenOne)
	before := bytes.Clone(db.envelope)
	input := []byte(telegramTokenTwo)
	next, err := store.Rotate(t.Context(), ref.ID, ref.Revision, input)
	if err != nil || next.ID != ref.ID || next.Revision != 2 || !bytes.Equal(input, []byte(telegramTokenTwo)) {
		t.Fatalf("rotation changed ref identity, wrong revision, or corrupted input: %v", err)
	}
	if len(db.execs) != 2 || len(cipher.encrypts) != 2 || cipher.encrypts[0] != cipher.encrypts[1] || bytes.Equal(before, db.envelope) {
		t.Fatal("rotation did not write fresh envelope with the exact existing context")
	}
	update := db.execs[1]
	if !strings.Contains(update.sql, "update mimas.backup_telegram_tokens") || !strings.Contains(strings.ReplaceAll(update.sql, " ", ""), "revision=revision+1whereid=$2andrevision=$3") || len(update.args) != 3 || update.args[1] != ref.ID || update.args[2] != ref.Revision {
		t.Fatalf("rotation lacks guarded write contract: %s", update.sql)
	}
	current := bytes.Clone(db.envelope)
	beforeDecrypt := len(cipher.decrypts)
	err = store.WithToken(t.Context(), ref, func([]byte) error { t.Error("stale ref invoked worker"); return nil })
	telegramTokenAssertRedacted(t, err, ErrTelegramTokenUnavailable)
	if len(cipher.decrypts) != beforeDecrypt {
		t.Fatal("stale ref decrypted the newer credential")
	}
	for _, attempt := range []struct {
		id       string
		revision int64
	}{{ref.ID, 1}, {telegramTokenWrongRow, 2}} {
		_, err := store.Rotate(t.Context(), attempt.id, attempt.revision, []byte(telegramTokenOne))
		telegramTokenAssertRedacted(t, err, ErrTelegramTokenConflict)
		if !bytes.Equal(current, db.envelope) || db.revision != 2 {
			t.Fatal("stale/foreign CAS changed the stored credential")
		}
	}
	_, err = store.Create(t.Context(), []byte(telegramTokenOne))
	telegramTokenAssertRedacted(t, err, ErrTelegramTokenConflict)
	if db.id != ref.ID || db.revision != 2 || !bytes.Equal(current, db.envelope) {
		t.Fatal("second insert replaced singleton")
	}
	telegramTokenWantPlain(t, store, next, telegramTokenTwo)
	telegramTokenAssertNoStoragePlaintext(t, db)
}

func TestTelegramTokenStoreRejectsDifferentAADAndPurpose(t *testing.T) {
	for _, name := range []string{"row", "column", "table", "purpose", "retired_key", "truncated", "invalid_plaintext"} {
		t.Run(name, func(t *testing.T) {
			store, db, cipher := telegramTokenFixture(t)
			ref := telegramTokenRefCreate(t, store, telegramTokenOne)
			where := cipher.encrypts[0]
			key := cipher.keys[0]
			switch name {
			case "row":
				where.RowID = telegramTokenWrongRow
			case "column":
				where.Column = "different_token_envelope"
			case "table":
				where.Table = "mimas.different_token_table"
			case "purpose":
				where.Purpose, key = cipher.keys[1].purpose, cipher.keys[1]
			case "retired_key":
				cipher.keys[0].retired = true
			}
			if name == "truncated" {
				db.envelope = bytes.Clone(db.envelope[:43])
			} else {
				plain := []byte(telegramTokenOne)
				if name == "invalid_plaintext" {
					plain = []byte("synthetic wrong credential form")
				}
				value, err := seal(key.key, key.id, where, plain)
				if err != nil {
					t.Fatal(err)
				}
				db.envelope = value
			}
			calls := 0
			err := store.WithToken(t.Context(), ref, func([]byte) error { calls++; return nil })
			telegramTokenAssertRedacted(t, err, ErrTelegramTokenUnavailable)
			if calls != 0 || len(db.execs) != 1 {
				t.Fatal("invalid envelope reached worker or was silently repaired")
			}
		})
	}
}

func TestTelegramTokenStoreUsesActiveDedicatedDEKWhileOldEnvelopeRemainsReadable(t *testing.T) {
	store, db, cipher := telegramTokenFixture(t)
	ref := telegramTokenRefCreate(t, store, telegramTokenOne)
	cipher.keys[0].active = false
	cipher.keys = append(cipher.keys, dataKey{id: telegramTokenNextKeyID, purpose: keypurpose.BackupTelegramToken, active: true, version: 2, key: testKey(t)})
	telegramTokenWantPlain(t, store, ref, telegramTokenOne)
	next, err := store.Rotate(t.Context(), ref.ID, ref.Revision, []byte(telegramTokenTwo))
	if err != nil || next.Revision != 2 {
		t.Fatalf("rotation with the new write-active key failed: %v", err)
	}
	keyID, err := envelopeID(db.envelope)
	if err != nil || keyID != telegramTokenNextKeyID {
		t.Fatal("new write didn't select the current dedicated DEK")
	}
	cipher.keys[0].retired = true
	telegramTokenWantPlain(t, store, next, telegramTokenTwo)
	telegramTokenAssertNoStoragePlaintext(t, db)
}

func telegramTokenDependencyFailure() error {
	return &url.Error{Op: "Post", URL: "https://api.telegram.org/bot" + telegramTokenOne + "/sendDocument", Err: errors.New("/srv/private/" + telegramTokenTwo)}
}

func TestTelegramTokenStoreSanitizesDependenciesAndWorkerFailure(t *testing.T) {
	for _, name := range []string{"encrypt", "insert", "query reference", "query envelope", "decrypt", "rotate", "worker"} {
		t.Run(name, func(t *testing.T) {
			store, db, cipher := telegramTokenFixture(t)
			ref := TelegramTokenRef{}
			if name != "encrypt" && name != "insert" {
				ref = telegramTokenRefCreate(t, store, telegramTokenOne)
			}
			before := bytes.Clone(db.envelope)
			cause := telegramTokenDependencyFailure()
			var err error
			var borrowed []byte
			calls := 0
			want := ErrTelegramTokenUnavailable
			worker := func(v []byte) error { calls++; borrowed = v; return cause }
			switch name {
			case "encrypt":
				cipher.encryptError = cause
				_, err = store.Create(t.Context(), []byte(telegramTokenOne))
			case "insert":
				db.execError = cause
				_, err = store.Create(t.Context(), []byte(telegramTokenOne))
			case "query reference":
				db.queryError = cause
				_, err = store.Reference(t.Context())
			case "query envelope":
				db.queryError = cause
				err = store.WithToken(t.Context(), ref, worker)
			case "decrypt":
				cipher.decryptError = cause
				err = store.WithToken(t.Context(), ref, worker)
			case "rotate":
				db.execError = cause
				_, err = store.Rotate(t.Context(), ref.ID, ref.Revision, []byte(telegramTokenTwo))
			case "worker":
				want = ErrTelegramTokenUse
				err = store.WithToken(t.Context(), ref, worker)
			}
			telegramTokenAssertRedacted(t, err, want)
			if errors.Is(err, cause) || !bytes.Equal(before, db.envelope) {
				t.Fatal("failure exposed cause or changed durable envelope")
			}
			if name == "worker" {
				if calls != 1 || len(borrowed) != len(telegramTokenOne) || !bytes.Equal(borrowed, make([]byte, len(borrowed))) {
					t.Fatal("callback failure did not wipe borrowed bytes")
				}
			} else if calls != 0 {
				t.Fatal("worker called with unsuccessful read/decrypt")
			}
			telegramTokenAssertNoStoragePlaintext(t, db)
		})
	}
}

func TestTelegramTokenStoreMissingAndInvalidInputsDoNotTouchSecrets(t *testing.T) {
	store, db, cipher := telegramTokenFixture(t)
	_, err := store.Reference(t.Context())
	telegramTokenAssertRedacted(t, err, ErrTelegramTokenUnavailable)
	called := false
	worker := func([]byte) error { called = true; return nil }
	err = store.WithToken(t.Context(), TelegramTokenRef{ID: telegramTokenWrongRow, Revision: 1}, worker)
	telegramTokenAssertRedacted(t, err, ErrTelegramTokenUnavailable)
	initialQueries := len(db.queries)
	for _, invalid := range []string{"", "missing-colon", "123:", "abc:fake", "123:contains space", telegramTokenOne + "\n", strings.Repeat("9", 300) + ":bad"} {
		_, err = store.Create(t.Context(), []byte(invalid))
		telegramTokenAssertRedacted(t, err, ErrTelegramTokenInvalid)
	}
	for _, row := range []string{"", "missing-uuid", "00000000-0000-0000-0000-000000000000", "12345678-1234-4AAA-8AAA-123456789ABC"} {
		_, err = store.Rotate(t.Context(), row, 1, []byte(telegramTokenOne))
		telegramTokenAssertRedacted(t, err, ErrTelegramTokenInvalid)
		err = store.WithToken(t.Context(), TelegramTokenRef{ID: row, Revision: 1}, worker)
		telegramTokenAssertRedacted(t, err, ErrTelegramTokenInvalid)
	}
	for _, revision := range []int64{0, -1, 1<<63 - 1} {
		_, err = store.Rotate(t.Context(), telegramTokenWrongRow, revision, []byte(telegramTokenOne))
		telegramTokenAssertRedacted(t, err, ErrTelegramTokenInvalid)
	}
	err = store.WithToken(t.Context(), TelegramTokenRef{ID: telegramTokenWrongRow, Revision: 1}, nil)
	telegramTokenAssertRedacted(t, err, ErrTelegramTokenInvalid)
	for _, badVersion := range []int64{0, -2} {
		err = store.WithToken(t.Context(), TelegramTokenRef{ID: telegramTokenWrongRow, Revision: badVersion}, worker)
		telegramTokenAssertRedacted(t, err, ErrTelegramTokenInvalid)
	}
	if called || len(db.execs) != 0 || len(db.queries) != initialQueries || len(cipher.encrypts)+len(cipher.decrypts) != 0 {
		t.Fatal("invalid credentials touched DB, crypto or callback")
	}
}

func TestTelegramTokenStoreCanceledContextDoesNotStartOperations(t *testing.T) {
	store, db, cipher := telegramTokenFixture(t)
	ctx, cancel := context.WithCancelCause(t.Context())
	cancel(telegramTokenDependencyFailure())
	_, createErr := store.Create(ctx, []byte(telegramTokenOne))
	_, rotateErr := store.Rotate(ctx, telegramTokenWrongRow, 1, []byte(telegramTokenTwo))
	_, refErr := store.Reference(ctx)
	workerErr := store.WithToken(ctx, TelegramTokenRef{ID: telegramTokenWrongRow, Revision: 1}, func([]byte) error { t.Error("canceled request invoked worker"); return nil })
	for _, err := range []error{createErr, rotateErr, refErr, workerErr} {
		telegramTokenAssertRedacted(t, err, context.Canceled)
	}
	if len(db.execs)+len(db.queries)+len(cipher.encrypts)+len(cipher.decrypts) != 0 {
		t.Fatal("canceled context reached persistence or cipher")
	}
}

func TestTelegramTokenStoreValidatesReferenceAndWriteCounts(t *testing.T) {
	store, db, cipher := telegramTokenFixture(t)
	db.badAffected = true
	ref, err := store.Create(t.Context(), []byte(telegramTokenOne))
	telegramTokenAssertRedacted(t, err, ErrTelegramTokenUnavailable)
	if ref != (TelegramTokenRef{}) {
		t.Fatal("reported successful insert despite unexpected affected rows")
	}
	db.badAffected = false
	ref = telegramTokenRefCreate(t, store, telegramTokenOne)
	db.badAffected = true
	rotated, err := store.Rotate(t.Context(), ref.ID, ref.Revision, []byte(telegramTokenTwo))
	telegramTokenAssertRedacted(t, err, ErrTelegramTokenUnavailable)
	if rotated != (TelegramTokenRef{}) {
		t.Fatal("reported successful rotation despite unexpected affected rows")
	}
	for _, bad := range []TelegramTokenRef{{ID: "invalid-row-id", Revision: 1}, {ID: ref.ID, Revision: 0}, {ID: ref.ID, Revision: -1}} {
		db.id, db.revision = bad.ID, bad.Revision
		got, err := store.Reference(t.Context())
		telegramTokenAssertRedacted(t, err, ErrTelegramTokenUnavailable)
		if got != (TelegramTokenRef{}) {
			t.Fatal("invalid DB reference returned as public metadata")
		}
	}
	if len(cipher.decrypts) != 0 {
		t.Fatal("reference validation attempted to decrypt credential")
	}
}

func TestTelegramTokenStoreHonorsExactSizeBoundary(t *testing.T) {
	store, db, _ := telegramTokenFixture(t)
	max := []byte("1000:" + strings.Repeat("a", 251))
	if len(max) != 256 {
		t.Fatal("invalid unit-test fixture")
	}
	ref := telegramTokenRefCreate(t, store, string(max))
	telegramTokenWantPlain(t, store, ref, string(max))
	next, err := store.Rotate(t.Context(), ref.ID, ref.Revision, append(max, 'b'))
	telegramTokenAssertRedacted(t, err, ErrTelegramTokenInvalid)
	if next != (TelegramTokenRef{}) || len(db.execs) != 1 || db.revision != 1 {
		t.Fatal("oversized token reached SQL")
	}
}

// A pgx-shaped recorder tests only the keyring's one-time provisioning
// branch. PostgreSQL lock/trigger/transaction semantics are not simulated.
type telegramTokenProvisionTx struct {
	pgx.Tx
	marker, tokenPresent         bool
	markerError, tokenCheckError error
	markAffected                 int
	reads, writes                []telegramTokenTestCall
}

func (tx *telegramTokenProvisionTx) QueryRow(_ context.Context, sql string, args ...any) pgx.Row {
	call := telegramTokenCapture(sql, args)
	tx.reads = append(tx.reads, call)
	return telegramTokenTestRow(func(dest ...any) error {
		switch function := call.sql; {
		case strings.Contains(function, "from mimas.backup_telegram_key_state where singleton"):
			if tx.markerError != nil {
				return tx.markerError
			}
			*dest[0].(*bool) = tx.marker
		case strings.Contains(function, "from mimas.backup_telegram_tokens"):
			if tx.tokenCheckError != nil {
				return tx.tokenCheckError
			}
			*dest[0].(*bool) = tx.tokenPresent
		default:
			return errors.New("unexpected provisioning query")
		}
		return nil
	})
}

func (tx *telegramTokenProvisionTx) Exec(_ context.Context, sql string, args ...any) (pgconn.CommandTag, error) {
	call := telegramTokenCapture(sql, args)
	tx.writes = append(tx.writes, call)
	switch {
	case strings.HasPrefix(call.sql, "insert into mimas.encryption_keys") || strings.HasPrefix(call.sql, "insert into mimas.audit_events"):
		return pgconn.NewCommandTag("INSERT 0 1"), nil
	case strings.HasPrefix(call.sql, "update mimas.backup_telegram_key_state"):
		return pgconn.NewCommandTag(fmt.Sprintf("UPDATE %d", tx.markAffected)), nil
	case strings.HasPrefix(call.sql, "select pg_advisory_xact_lock"):
		return pgconn.NewCommandTag("SELECT 1"), nil
	default:
		return pgconn.CommandTag{}, errors.New("unexpected provisioning statement")
	}
}

func TestTelegramTokenStoreKeyProvisioningFailsClosedWhenMetadataIsUnclear(t *testing.T) {
	for _, tc := range []struct {
		name                     string
		versions                 int
		marker, token, alreadyOK bool
		markerError, tokenError  error
		reads                    int
	}{
		{name: "known provisioned", versions: 2, marker: true, alreadyOK: true, reads: 1},
		{name: "missing marker", markerError: pgx.ErrNoRows, reads: 1},
		{name: "unreadable marker", markerError: telegramTokenDependencyFailure(), reads: 1},
		{name: "lost keys marker still present", marker: true, reads: 1},
		{name: "unexpected key without marker", versions: 1, reads: 1},
		{name: "incomplete token check", tokenError: telegramTokenDependencyFailure(), reads: 2},
		{name: "existing token without key", token: true, reads: 2},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ring := &Ring{kek: testKey(t)}
			tx := &telegramTokenProvisionTx{marker: tc.marker, tokenPresent: tc.token, markerError: tc.markerError, tokenCheckError: tc.tokenError}
			err := ring.addBackupTelegramPurpose(t.Context(), tx, tc.versions)
			if tc.alreadyOK {
				if err != nil {
					t.Fatal(err)
				}
			} else {
				if !errors.Is(err, ErrKey) {
					t.Fatal("unclear provisioning state not classified as key error")
				}
				for _, private := range []string{telegramTokenOne, telegramTokenTwo, "api.telegram.org/bot", "/srv/private/"} {
					if strings.Contains(err.Error(), private) {
						t.Fatal("private provisioning diagnostic")
					}
				}
			}
			if len(tx.reads) != tc.reads || len(tx.writes) != 0 {
				t.Fatalf("unexpected provisioning side effects: %d reads, %d writes", len(tx.reads), len(tx.writes))
			}
		})
	}
}

func TestTelegramTokenStoreFirstProvisionUsesWrappedKeyThenMarkerThenAudit(t *testing.T) {
	ring := &Ring{kek: testKey(t)}
	for _, mark := range []int{1, 0} {
		t.Run(fmt.Sprint(mark), func(t *testing.T) {
			tx := &telegramTokenProvisionTx{markAffected: mark}
			err := ring.addBackupTelegramPurpose(t.Context(), tx, 0)
			if len(tx.reads) != 2 || len(tx.writes) < 2 {
				t.Fatal("did not check marker and extant token before provisioning")
			}
			first, second := tx.writes[0], tx.writes[1]
			if !strings.HasPrefix(first.sql, "insert into mimas.encryption_keys") || len(first.args) != 4 || first.args[1] != keypurpose.BackupTelegramToken || first.args[2] != int64(1) {
				t.Fatal("first provision used wrong purpose/version or insert")
			}
			id, idOK := first.args[0].(string)
			wrapped, wrapOK := first.args[3].([]byte)
			if !idOK || !wrapOK || len(wrapped) != 60 || !telegramGeneratedUUID.MatchString(id) {
				t.Fatal("provisioning did not persist only a wrapped DEK and public metadata")
			}
			plain, unwrapErr := decrypt(ring.kek, wrapAAD(id, keypurpose.BackupTelegramToken, 1), wrapped)
			defer clear(plain)
			if unwrapErr != nil || len(plain) != 32 || bytes.Contains(wrapped, plain) {
				t.Fatal("provisioning did not wrap the generated key under established KEK and context")
			}
			if !strings.Contains(second.sql, "where singleton and not provisioned") || len(second.args) != 0 {
				t.Fatal("provisioning marker update not guarded")
			}
			if mark == 0 {
				if !errors.Is(err, ErrKey) || len(tx.writes) != 2 {
					t.Fatal("failed marker write reported success or attempted audit")
				}
				return
			}
			if err != nil || len(tx.writes) != 4 || !strings.HasPrefix(tx.writes[3].sql, "insert into mimas.audit_events") || tx.writes[3].args[2] != "keyring.purpose.add" {
				t.Fatalf("successful provisioning did not append expected audit: %v", err)
			}
			var auditDetails map[string]string
			detailBytes := []byte(tx.writes[3].args[6].(string))
			if json.Unmarshal(detailBytes, &auditDetails) != nil || len(auditDetails) != 1 || auditDetails["purpose"] != keypurpose.BackupTelegramToken {
				t.Fatal("provisioning audit carried anything except public purpose")
			}
		})
	}
}
