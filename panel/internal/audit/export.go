package audit

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"unicode/utf8"

	"github.com/jackc/pgx/v5"

	"github.com/1mishots/mimas/panel/internal/page"
)

// ExportPage is one bounded NDJSON attachment. Through is the inclusive
// ceiling chosen for the export; NextAfter is zero on the last page.
type ExportPage struct {
	Data      []byte
	Through   int64
	NextAfter int64
}

// Export reads an audit page and records its preparation in one transaction
// (ADR-0025). The authorized caller may release its bytes only after commit.
// Each page's ceiling excludes records appended after the first page,
// including records of the export itself.
func (s *Store) Export(ctx context.Context, f Filter, after int64, through *int64, limit int) (ExportPage, error) {
	if !validPage(f, after, limit) || limit > page.MaxLimit || len(f.Action) > 64 ||
		!utf8.ValidString(f.TargetID) || strings.ContainsRune(f.TargetID, 0) || (through != nil && *through < after) {
		return ExportPage{}, fmt.Errorf("%w: export page or filter", ErrInvalid)
	}

	var out ExportPage
	err := pgx.BeginTxFunc(ctx, s.pool, pgx.TxOptions{IsoLevel: pgx.RepeatableRead}, func(tx pgx.Tx) error {
		if err := tx.QueryRow(ctx, `SELECT coalesce(max(id), 0) FROM mimas.audit_events`).Scan(&out.Through); err != nil {
			return err
		}
		if through != nil {
			if *through > out.Through {
				return fmt.Errorf("%w: through is above the last committed audit id", ErrInvalid)
			}
			out.Through = *through
		}

		entries, err := listEntries(ctx, tx, f, after, out.Through, limit+1)
		if err != nil {
			return err
		}
		if len(entries) > limit {
			entries = entries[:limit]
			out.NextAfter = entries[limit-1].ID
		}

		var data bytes.Buffer
		enc := json.NewEncoder(&data)
		enc.SetEscapeHTML(false)
		for _, entry := range entries {
			if err := enc.Encode(entry); err != nil {
				return err
			}
		}
		out.Data = data.Bytes()
		details := map[string]any{
			"after": after, "through": out.Through, "count": len(entries),
			"filtered": f.Action != "" || f.TargetID != "",
		}
		if len(entries) != 0 {
			details["first_id"] = entries[0].ID
			details["last_id"] = entries[len(entries)-1].ID
		}
		return Record(ctx, tx, Event{Action: "audit.export", TargetKind: "audit", Outcome: "prepared", Details: details})
	})
	if err != nil {
		return ExportPage{}, err
	}
	return out, nil
}
