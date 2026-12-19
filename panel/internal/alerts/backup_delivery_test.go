package alerts

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"reflect"
	"strings"
	"sync"
	"testing"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
)

// These are unit tests of the adapter and its SQL/argument contract. The fake
// executor records statements; it does not pretend to execute PostgreSQL.
var _ BackupDeliveryExecutor = (pgx.Tx)(nil)

const backupDeliveryTestDigest = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
const backupDeliveryTestSecret = "123456:synthetic_do_not_reflect_this_secret"

type backupDeliverySQLCall struct {
	ctx  context.Context
	sql  string
	args []any
}

type backupDeliverySQLRecorder struct {
	mu    sync.Mutex
	calls []backupDeliverySQLCall
	err   error
	tag   pgconn.CommandTag
}

func (r *backupDeliverySQLRecorder) Exec(ctx context.Context, sql string, args ...any) (pgconn.CommandTag, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.calls = append(r.calls, backupDeliverySQLCall{ctx: ctx, sql: sql, args: append([]any(nil), args...)})
	return r.tag, r.err
}

func (r *backupDeliverySQLRecorder) snapshot() []backupDeliverySQLCall {
	r.mu.Lock()
	defer r.mu.Unlock()
	return append([]backupDeliverySQLCall(nil), r.calls...)
}

func backupDeliveryErrorHasNoPrivateCause(t *testing.T, err error, private ...string) {
	t.Helper()
	if err == nil {
		t.Fatal("expected an error")
	}
	for _, rendered := range []string{err.Error(), fmt.Sprintf("%v", err), fmt.Sprintf("%+v", err), fmt.Sprintf("%#v", err)} {
		for _, forbidden := range append(private, backupDeliveryTestSecret, "api.telegram.org/bot", "/srv/mimas-private/") {
			if forbidden != "" && strings.Contains(rendered, forbidden) {
				t.Fatalf("error reflected private data: %q", rendered)
			}
		}
	}
	if errors.Unwrap(err) != nil {
		t.Fatal("adapter error wraps an unsafe cause")
	}
}

func TestBackupDeliveryAllowedReasonsUseSingleSafeResourceKey(t *testing.T) {
	for _, reason := range []BackupDeliveryReason{BackupDeliveryConfiguration, BackupDeliveryRetryExhausted, BackupDeliveryMetadataOnly} {
		t.Run(string(reason), func(t *testing.T) {
			exec := &backupDeliverySQLRecorder{tag: pgconn.NewCommandTag("INSERT 0 1")}
			type ctxKey struct{}
			ctx := context.WithValue(t.Context(), ctxKey{}, "caller_transaction")
			if err := RaiseBackupDelivery(ctx, exec, backupDeliveryTestDigest, reason); err != nil {
				t.Fatal(err)
			}
			calls := exec.snapshot()
			if len(calls) != 1 {
				t.Fatalf("%d statements, want one atomic upsert", len(calls))
			}
			c := calls[0]
			if c.ctx != ctx {
				t.Fatal("adapter replaced caller context")
			}
			if strings.Contains(c.sql, backupDeliveryTestDigest) || strings.Contains(c.sql, string(reason)) {
				t.Fatal("data interpolated into SQL")
			}
			if !strings.Contains(strings.ToLower(c.sql), "insert into mimas.alerts") {
				t.Fatal("not an alerts insertion")
			}
			if len(c.args) != 5 {
				t.Fatalf("%d args, want code/severity/resource-kind/digest/details", len(c.args))
			}
			if c.args[0] != CodeBackupDelivery || c.args[1] != SeverityWarning || c.args[2] != "backup_ciphertext" || c.args[3] != backupDeliveryTestDigest {
				t.Fatalf("unsafe or unstable resource: %#v", c.args[:4])
			}
			var details map[string]any
			data, ok := c.args[4].(string)
			if !ok || json.Unmarshal([]byte(data), &details) != nil {
				t.Fatal("details are not a JSON object string")
			}
			want := map[string]any{"reason": string(reason), "reason_" + string(reason): "true"}
			if !reflect.DeepEqual(details, want) {
				t.Fatalf("details = %#v, want %#v", details, want)
			}
		})
	}
}

func TestBackupDeliveryInvalidDigestIsRejectedBeforeSQL(t *testing.T) {
	for name, digest := range map[string]string{
		"empty": "", "short": strings.Repeat("a", 63), "long": strings.Repeat("a", 65),
		"upper": strings.ToUpper(backupDeliveryTestDigest), "nonhex": strings.Repeat("g", 64),
		"leading_space": " " + backupDeliveryTestDigest, "trailing_space": backupDeliveryTestDigest + " ",
		"newline": backupDeliveryTestDigest + "\n", "nul": backupDeliveryTestDigest + "\x00",
		"unicode": strings.Repeat("а", 64), "token": backupDeliveryTestSecret,
		"path": "/srv/mimas-private/backup.age", "prefixed": "sha256:" + backupDeliveryTestDigest,
	} {
		t.Run(name, func(t *testing.T) {
			exec := &backupDeliverySQLRecorder{}
			err := RaiseBackupDelivery(t.Context(), exec, digest, BackupDeliveryConfiguration)
			backupDeliveryErrorHasNoPrivateCause(t, err, digest)
			if !errors.Is(err, ErrInvalid) {
				t.Fatalf("error = %v, want ErrInvalid", err)
			}
			if len(exec.snapshot()) != 0 {
				t.Fatal("invalid digest reached SQL")
			}
		})
	}
}

func TestBackupDeliveryOnlyFixedReasonsReachSQL(t *testing.T) {
	for _, reason := range []BackupDeliveryReason{"", "waiting", "archive", "sent", "configuration ", "Configuration", "retrying", "timeout", "429", "configuration' OR TRUE --", BackupDeliveryReason(backupDeliveryTestSecret), "/srv/mimas-private/backup.age"} {
		t.Run(string(reason), func(t *testing.T) {
			exec := &backupDeliverySQLRecorder{}
			err := RaiseBackupDelivery(t.Context(), exec, backupDeliveryTestDigest, reason)
			backupDeliveryErrorHasNoPrivateCause(t, err, string(reason))
			if !errors.Is(err, ErrInvalid) {
				t.Fatalf("error = %v, want ErrInvalid", err)
			}
			if len(exec.snapshot()) != 0 {
				t.Fatal("unapproved reason reached SQL")
			}
		})
	}
}

func TestBackupDeliveryStoreFailureIsSanitizedWithoutWrapping(t *testing.T) {
	for name, underlying := range map[string]error{
		"message": errors.New(backupDeliveryTestSecret + " /srv/mimas-private/backup.age"),
		"url":     &url.Error{Op: "Post", URL: "https://api.telegram.org/bot" + backupDeliveryTestSecret + "/sendDocument", Err: errors.New("synthetic connection failure")},
		"cancel":  context.Canceled,
	} {
		t.Run(name, func(t *testing.T) {
			exec := &backupDeliverySQLRecorder{err: underlying}
			err := RaiseBackupDelivery(t.Context(), exec, backupDeliveryTestDigest, BackupDeliveryRetryExhausted)
			backupDeliveryErrorHasNoPrivateCause(t, err)
			if err != ErrBackupDeliveryStore || errors.Is(err, underlying) {
				t.Fatalf("error = %v, want static storage error only", err)
			}
			if len(exec.snapshot()) != 1 {
				t.Fatal("storage failure retried or skipped")
			}
		})
	}
}

func TestBackupDeliveryNilAndCancelledInputsNeverExecute(t *testing.T) {
	t.Run("nil_executor", func(t *testing.T) {
		err := RaiseBackupDelivery(t.Context(), nil, backupDeliveryTestDigest, BackupDeliveryConfiguration)
		backupDeliveryErrorHasNoPrivateCause(t, err)
	})
	t.Run("nil_context", func(t *testing.T) {
		exec := &backupDeliverySQLRecorder{}
		err := RaiseBackupDelivery(nil, exec, backupDeliveryTestDigest, BackupDeliveryConfiguration)
		backupDeliveryErrorHasNoPrivateCause(t, err)
		if len(exec.snapshot()) != 0 {
			t.Fatal("nil context reached SQL")
		}
	})
	t.Run("cancelled_context", func(t *testing.T) {
		ctx, cancel := context.WithCancelCause(t.Context())
		cancel(errors.New(backupDeliveryTestSecret))
		exec := &backupDeliverySQLRecorder{}
		err := RaiseBackupDelivery(ctx, exec, backupDeliveryTestDigest, BackupDeliveryConfiguration)
		backupDeliveryErrorHasNoPrivateCause(t, err)
		if len(exec.snapshot()) != 0 {
			t.Fatal("cancelled request reached SQL")
		}
	})
}

func TestBackupDeliveryNoOpCommandTagIsSuccess(t *testing.T) {
	// PostgreSQL reports zero affected rows for an already-seen reason. The
	// adapter must not invent a failure or send another statement in that case.
	for _, command := range []string{"INSERT 0 0", "INSERT 0 1"} {
		t.Run(command, func(t *testing.T) {
			exec := &backupDeliverySQLRecorder{tag: pgconn.NewCommandTag(command)}
			if err := RaiseBackupDelivery(t.Context(), exec, backupDeliveryTestDigest, BackupDeliveryConfiguration); err != nil {
				t.Fatal(err)
			}
			if len(exec.snapshot()) != 1 {
				t.Fatal("adapter retried a no-op")
			}
		})
	}
}

func TestBackupDeliveryCatalogHasSafeBilingualCopy(t *testing.T) {
	k, ok := catalog[CodeBackupDelivery]
	if !ok || k.severity != SeverityWarning {
		t.Fatal("backup alert missing or wrong severity")
	}
	for name, text := range map[string]string{"ru": k.text.RU, "en": k.text.EN, "next_ru": k.next.RU, "next_en": k.next.EN} {
		if strings.TrimSpace(text) == "" {
			t.Fatalf("missing %s catalog copy", name)
		}
		if strings.Contains(text, backupDeliveryTestSecret) || strings.Contains(text, "api.telegram.org/bot") {
			t.Fatal("catalog contains private data")
		}
	}
	if !strings.Contains(k.text.RU, "Telegram") || !strings.Contains(k.text.EN, "Telegram") {
		t.Fatal("catalog fails to identify delivery channel")
	}
	count := 0
	for _, code := range Codes() {
		if code == CodeBackupDelivery {
			count++
		}
	}
	if count != 1 {
		t.Fatalf("catalog exposes backup code %d times", count)
	}
	for _, code := range []string{CodeAdminRecovered, CodePanelRestored, CodeNodeUnreachable} {
		if _, ok := catalog[code]; !ok {
			t.Fatalf("existing code %s removed", code)
		}
	}
}

func TestBackupDeliveryAdapterHasNoSharedMutableState(t *testing.T) {
	exec := &backupDeliverySQLRecorder{}
	var wg sync.WaitGroup
	for i := 0; i < 24; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			reasons := []BackupDeliveryReason{BackupDeliveryConfiguration, BackupDeliveryRetryExhausted, BackupDeliveryMetadataOnly}
			if err := RaiseBackupDelivery(t.Context(), exec, backupDeliveryTestDigest, reasons[i%len(reasons)]); err != nil {
				t.Error(err)
			}
		}(i)
	}
	wg.Wait()
	if len(exec.snapshot()) != 24 {
		t.Fatal("concurrent requests lost or duplicated before executor")
	}
}

type backupDeliveryTxRecorder struct {
	pgx.Tx
	recorder *backupDeliverySQLRecorder
}

func (r *backupDeliveryTxRecorder) Exec(ctx context.Context, sql string, args ...any) (pgconn.CommandTag, error) {
	return r.recorder.Exec(ctx, sql, args...)
}

func TestBackupDeliveryGenericRaiseCannotBypassReasonDeduplication(t *testing.T) {
	recorder := &backupDeliverySQLRecorder{}
	tx := &backupDeliveryTxRecorder{recorder: recorder}
	err := Raise(t.Context(), tx, Alert{Code: CodeBackupDelivery, ResourceKind: "backup_ciphertext", ResourceID: backupDeliveryTestDigest, Details: map[string]string{"reason": backupDeliveryTestSecret}})
	if err != ErrInvalid {
		t.Fatalf("generic Raise accepted delivery alert: %v", err)
	}
	backupDeliveryErrorHasNoPrivateCause(t, err)
	if len(recorder.snapshot()) != 0 {
		t.Fatal("generic Raise bypassed terminal reason allowlist/deduplication")
	}
}

func TestBackupDeliveryTypedNilExecutorIsRejected(t *testing.T) {
	var nilExecutor *backupDeliverySQLRecorder
	err := RaiseBackupDelivery(t.Context(), nilExecutor, backupDeliveryTestDigest, BackupDeliveryConfiguration)
	if err != ErrInvalid {
		t.Fatalf("typed nil executor: %v", err)
	}
}

func TestBackupDeliverySQLContractMergesReasonSetAndLeavesRepeatsUntouched(t *testing.T) {
	exec := &backupDeliverySQLRecorder{}
	if err := RaiseBackupDelivery(t.Context(), exec, backupDeliveryTestDigest, BackupDeliveryConfiguration); err != nil {
		t.Fatal(err)
	}
	// This asserts the actual SQL sent to PostgreSQL, not simulated database
	// behavior. The conflict key gives one row per ciphertext, while removing
	// the display 'reason' before containment makes A/B/A an exact no-op for
	// the previously seen A flag. Existing first_seen_at is not assigned.
	got := strings.Join(strings.Fields(exec.snapshot()[0].sql), " ")
	want := strings.Join(strings.Fields(`INSERT INTO mimas.alerts AS a (code, severity, resource_kind, resource_id, details)
		VALUES ($1, $2, $3, $4, $5::jsonb)
		ON CONFLICT (code, resource_kind, resource_id) DO UPDATE SET
			state = 'open', severity = EXCLUDED.severity,
			last_seen_at = greatest(clock_timestamp(), a.last_seen_at),
			occurrences = a.occurrences + 1, details = a.details || EXCLUDED.details,
			acknowledged_by = NULL, acknowledged_at = NULL
		WHERE NOT (a.details @> (EXCLUDED.details - 'reason'))`), " ")
	if got != want {
		t.Fatalf("terminal alert SQL changed its deduplication/acknowledgement contract:\n%s", got)
	}
}

func TestBackupDeliveryDistinctCiphertextsHaveDistinctResourceKeys(t *testing.T) {
	exec := &backupDeliverySQLRecorder{}
	digests := []string{backupDeliveryTestDigest, strings.Repeat("0", 64), strings.Repeat("f", 64)}
	for _, digest := range digests {
		if err := RaiseBackupDelivery(t.Context(), exec, digest, BackupDeliveryConfiguration); err != nil {
			t.Fatal(err)
		}
	}
	calls := exec.snapshot()
	for i, c := range calls {
		if c.args[0] != CodeBackupDelivery || c.args[2] != "backup_ciphertext" || c.args[3] != digests[i] {
			t.Fatal("generation key rewritten, truncated or merged with another ciphertext")
		}
	}
}
