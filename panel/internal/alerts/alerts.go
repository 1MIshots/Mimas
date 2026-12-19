// Package alerts keeps the "needs attention" catalog (ТЗ §10.1 alerts;
// ADR-0026 п. 9; A2 step 10г-2): code, severity, resource, first and last
// detection, repeat count, state and the next action. One row per code and
// resource; a repeat counts and opens it again. The Dashboard's "needs
// attention" block reads the open ones. An Administrator acknowledges an
// alert by the number of occurrences seen: a newer occurrence is never
// acknowledged unseen.
package alerts

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/audit"
)

var (
	ErrInvalid  = errors.New("invalid alert request")
	ErrNotFound = errors.New("alert not found")
	// ErrChanged: the alert occurred again after the view being acknowledged.
	ErrChanged = errors.New("the alert occurred again since it was seen; read it again")
)

// Severity of an alert.
type Severity string

const (
	SeverityInfo     Severity = "info"
	SeverityWarning  Severity = "warning"
	SeverityCritical Severity = "critical"
)

// State of an alert.
type State string

const (
	StateOpen         State = "open"
	StateAcknowledged State = "acknowledged"
	StateResolved     State = "resolved"
)

// Codes of the catalog.
const (
	// CodeAdminRecovered: an account's access was recovered from the host
	// (ADR-0026 п. 9).
	CodeAdminRecovered = "admin.recovered"
	// CodePanelRestored: the panel was restored from a backup and is in
	// recovery mode (ADR-0024 п. 3); the resource is the restore.
	CodePanelRestored = "panel.restored"
	// CodeNodeUnreachable: an Administrator declared a node that stays
	// silent after a restore unreachable (ADR-0024 п. 7); the resource is the
	// node.
	CodeNodeUnreachable = "node.unreachable"
	// CodeBackupDelivery: an optional backup delivery needs attention (ADR-0029).
	// Use RaiseBackupDelivery rather than Raise to retain reason deduplication.
	CodeBackupDelivery = "backup.delivery"
)

// Text is a message in Russian and English.
type Text struct {
	RU string `json:"ru"`
	EN string `json:"en"`
}

type kind struct {
	severity   Severity
	text, next Text
}

// catalog: every code an alert may have, with its severity, its text and
// the next action. Raise refuses any other code.
var catalog = map[string]kind{
	CodeBackupDelivery: {
		severity: SeverityWarning,
		text: Text{RU: "Доставка резервной копии в Telegram требует внимания: проверьте причины в подробностях. Локальная копия не отменена.",
			EN: "Backup delivery to Telegram needs attention: check the reasons in the details. The local backup has not been cancelled."},
		next: Text{RU: "Проверьте настройку личного чата и состояние доставки. Если попытки исчерпаны или файл слишком велик, получите копию из независимого хранилища и сверьте SHA-256 с доверенным реестром. Не считайте потерю ответа подтверждением отсутствия отправки. Затем отметьте, что видели.",
			EN: "Check the private-chat configuration and delivery status. If retries were exhausted or the file is too large, obtain the backup from independent storage and compare its SHA-256 with a trusted registry. A lost response does not prove that nothing was sent. Then mark it as seen."},
	},
	CodeAdminRecovered: {
		severity: SeverityCritical,
		text: Text{RU: "Доступ учётной записи восстановлен с сервера: пароль заменён, TOTP сброшен, все сессии закрыты.",
			EN: "The account's access was recovered from the host: the password was replaced, TOTP reset and every session ended."},
		next: Text{RU: "Убедитесь, что восстановление делали вы или ваш администратор; если нет — смените пароли и проверьте, кто имеет доступ к серверу. Затем отметьте, что видели.",
			EN: "Make sure that you or your administrator did it; if not, change the passwords and check who has access to the host. Then mark it as seen."},
	},
	CodePanelRestored: {
		severity: SeverityCritical,
		text: Text{RU: "Панель восстановлена из резервной копии и стоит в режиме восстановления: нодам ничего не выдаётся.",
			EN: "The panel was restored from a backup and is in recovery mode: nothing is handed out to the nodes."},
		next: Text{RU: "Проведите сверку с нодами и ботом по инструкции восстановления. Если восстановление делали не вы — проверьте, кто имеет доступ к серверу. Затем отметьте, что видели.",
			EN: "Reconcile with the nodes and the bot as the recovery runbook says. If you did not restore the panel, check who has access to the host. Then mark it as seen."},
	},
	CodeNodeUnreachable: {
		severity: SeverityCritical,
		text: Text{RU: "Нода объявлена недоступной после восстановления: её неизвестный трафик помечен как неточный, а выданные ей сроки доступа действуют до leases_until.",
			EN: "The node was declared unreachable after a restore: its unknown usage is marked uncertain, and the leases it holds stay valid until leases_until."},
		next: Text{RU: "Проверьте сервер ноды. До leases_until пользователи ещё могут работать через неё. Когда нода вернётся, она пройдёт сверку сама. Затем отметьте, что видели.",
			EN: "Check the node's server. Until leases_until its users may still work through it. When the node comes back, it reconciles by itself. Then mark it as seen."},
	},
}

// Codes returns the codes of the catalog.
func Codes() []string {
	codes := make([]string, 0, len(catalog))
	for c := range catalog {
		codes = append(codes, c)
	}
	return codes
}

// Alert is what Raise records.
type Alert struct {
	Code         string
	ResourceKind string
	ResourceID   string
	Details      map[string]string // short public values, never a secret
}

// Entry is a stored alert with its text.
type Entry struct {
	ID             string            `json:"id"`
	Code           string            `json:"code"`
	Severity       Severity          `json:"severity"`
	ResourceKind   string            `json:"resource_kind"`
	ResourceID     string            `json:"resource_id"`
	State          State             `json:"state"`
	FirstSeenAt    time.Time         `json:"first_seen_at"`
	LastSeenAt     time.Time         `json:"last_seen_at"`
	Occurrences    int64             `json:"occurrences"`
	Details        map[string]string `json:"details"`
	AcknowledgedBy string            `json:"acknowledged_by,omitempty"`
	AcknowledgedAt *time.Time        `json:"acknowledged_at,omitempty"`
	Text           Text              `json:"text"`
	Next           Text              `json:"next"`
}

var (
	detailKey   = regexp.MustCompile(`^[a-z_]{1,32}$`)
	uuidPattern = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
)

// Raise records an occurrence in the transaction of the change it reports:
// a new alert is open with one occurrence; a known one (same code and
// resource) counts one more, takes the new details and is open again, even
// if it was acknowledged.
func Raise(ctx context.Context, tx pgx.Tx, a Alert) error {
	// This catalog entry has an idempotent, reason-allowlisted writer. Do not
	// let the generic occurrence-counting path bypass its privacy/duplication
	// contract. Other catalog entries retain their existing semantics.
	if a.Code == CodeBackupDelivery {
		return ErrInvalid
	}
	k, ok := catalog[a.Code]
	if !ok {
		return fmt.Errorf("%w: unknown code %q", ErrInvalid, a.Code)
	}
	if a.ResourceKind == "" || len(a.ResourceKind) > 32 || a.ResourceID == "" || len(a.ResourceID) > 128 {
		return fmt.Errorf("%w: resource", ErrInvalid)
	}
	for key, value := range a.Details {
		if !detailKey.MatchString(key) || audit.NamesASecret(key) || len(value) > 256 {
			return fmt.Errorf("%w: detail %q", ErrInvalid, key)
		}
	}
	details := a.Details
	if details == nil {
		details = map[string]string{}
	}
	data, err := json.Marshal(details)
	if err != nil {
		return fmt.Errorf("%w: details: %v", ErrInvalid, err)
	}
	_, err = tx.Exec(ctx, `INSERT INTO mimas.alerts AS a (code, severity, resource_kind, resource_id, details)
		VALUES ($1, $2, $3, $4, $5)
		ON CONFLICT (code, resource_kind, resource_id) DO UPDATE SET state = 'open', severity = EXCLUDED.severity,
			last_seen_at = greatest(clock_timestamp(), a.last_seen_at), occurrences = a.occurrences + 1, details = EXCLUDED.details,
			acknowledged_by = NULL, acknowledged_at = NULL`,
		a.Code, k.severity, a.ResourceKind, a.ResourceID, string(data))
	return err
}

// Store reads and acknowledges alerts.
type Store struct{ pool *pgxpool.Pool }

func New(pool *pgxpool.Pool) *Store { return &Store{pool: pool} }

// List returns a page of the alerts in state, in the order they first
// appeared; after is the id of the last alert of the previous page.
func (s *Store) List(ctx context.Context, state State, after string, limit int) ([]Entry, error) {
	switch state {
	case StateOpen, StateAcknowledged, StateResolved:
	default:
		return nil, fmt.Errorf("%w: state must be open, acknowledged or resolved", ErrInvalid)
	}
	if after != "" {
		var known bool
		if uuidPattern.MatchString(after) {
			if err := s.pool.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM mimas.alerts WHERE id = $1)`, after).Scan(&known); err != nil {
				return nil, err
			}
		}
		if !known {
			return nil, fmt.Errorf("%w: after must be the id of an alert", ErrInvalid)
		}
	}
	rows, err := s.pool.Query(ctx, `SELECT id, code, severity, resource_kind, resource_id, state, first_seen_at, last_seen_at,
			occurrences, details, coalesce(acknowledged_by::text, ''), acknowledged_at
		FROM mimas.alerts
		WHERE state = $1 AND ($2 = '' OR (first_seen_at, id) > (SELECT first_seen_at, id FROM mimas.alerts WHERE id = nullif($2, '')::uuid))
		ORDER BY first_seen_at, id LIMIT $3`, state, after, limit)
	if err != nil {
		return nil, err
	}
	list, err := pgx.CollectRows(rows, func(row pgx.CollectableRow) (Entry, error) {
		var e Entry
		var details []byte
		err := row.Scan(&e.ID, &e.Code, &e.Severity, &e.ResourceKind, &e.ResourceID, &e.State, &e.FirstSeenAt, &e.LastSeenAt,
			&e.Occurrences, &details, &e.AcknowledgedBy, &e.AcknowledgedAt)
		if err == nil {
			err = json.Unmarshal(details, &e.Details)
		}
		k := catalog[e.Code]
		e.Text, e.Next = k.text, k.next
		return e, err
	})
	if err != nil {
		return nil, err
	}
	return list, nil
}

// Acknowledge marks an open alert as seen by the administrator adminID
// (the route lets only an Administrator call it), if it still has the
// occurrences that were seen; it is audited. An alert that is no longer
// open is left as it is: acknowledging twice changes nothing.
func (s *Store) Acknowledge(ctx context.Context, adminID, id string, occurrences int64) error {
	if occurrences < 1 {
		return fmt.Errorf("%w: occurrences must be the positive count that was seen", ErrInvalid)
	}
	if !uuidPattern.MatchString(id) {
		return ErrNotFound
	}
	return pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		var state State
		var current int64
		var code string
		err := tx.QueryRow(ctx, `SELECT state, occurrences, code FROM mimas.alerts WHERE id = $1 FOR UPDATE`, id).Scan(&state, &current, &code)
		if errors.Is(err, pgx.ErrNoRows) {
			return ErrNotFound
		}
		if err != nil {
			return err
		}
		if state != StateOpen {
			return nil
		}
		if current != occurrences {
			return ErrChanged
		}
		if _, err := tx.Exec(ctx, `UPDATE mimas.alerts SET state = 'acknowledged', acknowledged_by = $2, acknowledged_at = clock_timestamp()
			WHERE id = $1`, id, adminID); err != nil {
			return err
		}
		return audit.Record(ctx, tx, audit.Event{Action: "alert.acknowledge", TargetKind: "alert", TargetID: id,
			Details: map[string]any{"code": code, "occurrences": occurrences}})
	})
}
