package backup

import (
	"context"
	"errors"
	"fmt"
	"math"
	"reflect"
	"strings"
	"testing"

	tokencrypto "github.com/1mishots/mimas/panel/internal/crypto"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgtype"
)

type metadataUnitRow func(...any) error

func (r metadataUnitRow) Scan(out ...any) error { return r(out...) }

type metadataUnitDB struct {
	row   metadataUnitRow
	calls int
	sql   string
	args  []any
}

func (db *metadataUnitDB) QueryRow(_ context.Context, sql string, args ...any) pgx.Row {
	db.calls++
	db.sql = sql
	db.args = args
	return db.row
}
func metadataUnitStore(row metadataUnitRow) (*DeliveryMetadataStore, *metadataUnitDB) {
	db := &metadataUnitDB{row: row}
	return &DeliveryMetadataStore{db: db}, db
}
func metadataUnitData() DeliveryRestoreMetadata {
	return DeliveryRestoreMetadata{ChatID: 7654321, TokenRef: settingsUnitRef(17)}
}
func metadataUnitReadRow(rev int64, md DeliveryRestoreMetadata, present, current bool) metadataUnitRow {
	return func(out ...any) error {
		*out[0].(*int64) = rev
		*out[1].(*pgtype.Int8) = pgtype.Int8{Int64: md.ChatID, Valid: present}
		*out[2].(*pgtype.Text) = pgtype.Text{String: md.TokenRef.ID, Valid: present}
		*out[3].(*pgtype.Int8) = pgtype.Int8{Int64: md.TokenRef.Revision, Valid: present}
		*out[4].(*bool) = current
		return nil
	}
}

func TestDeliveryMetadataNilAndContext(t *testing.T) {
	if s, err := NewDeliveryMetadataStore(nil); s != nil || err != ErrDeliveryMetadataInvalid {
		t.Fatal("nil constructor accepted")
	}
	var nilStore *DeliveryMetadataStore
	if _, err := nilStore.Read(context.Background()); err != ErrDeliveryMetadataUnavailable {
		t.Fatal(err)
	}
	s, db := metadataUnitStore(nil)
	canceled, cancel := context.WithCancel(context.Background())
	cancel()
	for _, ctx := range []context.Context{nil, canceled} {
		want := error(ErrDeliveryMetadataInvalid)
		if ctx != nil {
			want = context.Canceled
		}
		if _, err := s.Read(ctx); err != want {
			t.Fatal(err)
		}
		if _, err := s.Loader(ctx); err != want {
			t.Fatal(err)
		}
		if _, err := s.Set(ctx, 0, metadataUnitData()); err != want {
			t.Fatal(err)
		}
		if _, err := s.Clear(ctx, 0); err != want {
			t.Fatal(err)
		}
	}
	if db.calls != 0 {
		t.Fatal("invalid context reached SQL")
	}
}

func TestDeliveryMetadataUnconfiguredControlIsNotLoader(t *testing.T) {
	s, _ := metadataUnitStore(metadataUnitReadRow(0, DeliveryRestoreMetadata{}, false, false))
	got, err := s.Read(context.Background())
	if err != nil || got != (DeliveryMetadataSnapshot{}) {
		t.Fatal("unconfigured row not empty")
	}
	if got, err := s.Loader(context.Background()); err != ErrDeliveryMetadataUnavailable || got != (DeliveryRestoreMetadata{}) {
		t.Fatal("unconfigured loader accepted")
	}
}

func TestDeliveryMetadataReadAndLoaderExactSnapshot(t *testing.T) {
	md := metadataUnitData()
	s, db := metadataUnitStore(metadataUnitReadRow(4, md, true, true))
	got, err := s.Read(context.Background())
	if err != nil || got.Revision != 4 || !got.Configured || !got.TokenCurrent || got.Metadata != md {
		t.Fatal("incorrect snapshot")
	}
	if got, err := s.Loader(context.Background()); err != nil || got != md {
		t.Fatal("loader changed exact pair")
	}
	if !strings.Contains(db.sql, "t.id=m.token_id AND t.revision=m.token_revision") || strings.Contains(db.sql, "token_envelope") {
		t.Fatal("not a single exact metadata-only snapshot")
	}
}

func TestDeliveryMetadataStaleReadNeverUpgrades(t *testing.T) {
	md := metadataUnitData()
	s, _ := metadataUnitStore(metadataUnitReadRow(4, md, true, false))
	got, err := s.Read(context.Background())
	if err != nil || got.Metadata != md || !got.Configured || got.TokenCurrent || got.Revision != 4 {
		t.Fatal("stale row relabeled/lost repair revision")
	}
	if got, err := s.Loader(context.Background()); err != ErrDeliveryMetadataUnavailable || got != (DeliveryRestoreMetadata{}) {
		t.Fatal("stale loader accepted")
	}
}

func TestDeliveryMetadataReadMalformedFailsClosed(t *testing.T) {
	for _, tc := range []struct {
		name string
		row  metadataUnitRow
	}{
		{"negative revision", metadataUnitReadRow(-1, metadataUnitData(), true, true)},
		{"configured zero revision", metadataUnitReadRow(0, metadataUnitData(), true, true)},
		{"bad chat", metadataUnitReadRow(2, DeliveryRestoreMetadata{ChatID: -1, TokenRef: settingsUnitRef(1)}, true, true)},
		{"bad ref", metadataUnitReadRow(2, DeliveryRestoreMetadata{ChatID: 1}, true, false)},
		{"partial tuple", func(out ...any) error {
			*out[0].(*int64) = 2
			*out[1].(*pgtype.Int8) = pgtype.Int8{Int64: 1, Valid: true}
			return nil
		}},
		{"impossible match", metadataUnitReadRow(2, DeliveryRestoreMetadata{}, false, true)},
		{"missing control", func(...any) error { return pgx.ErrNoRows }},
		{"SQL failure", func(...any) error { return errors.New("synthetic secret db detail") }},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s, _ := metadataUnitStore(tc.row)
			got, err := s.Read(context.Background())
			if err != ErrDeliveryMetadataUnavailable || got != (DeliveryMetadataSnapshot{}) {
				t.Fatal("malformed row exposed")
			}
		})
	}
}

func TestDeliveryMetadataInvalidWriteNoSQL(t *testing.T) {
	for _, tc := range []struct {
		rev int64
		md  DeliveryRestoreMetadata
	}{
		{-1, metadataUnitData()}, {math.MaxInt64, metadataUnitData()}, {0, DeliveryRestoreMetadata{}},
		{0, DeliveryRestoreMetadata{ChatID: -1, TokenRef: settingsUnitRef(1)}},
		{0, DeliveryRestoreMetadata{ChatID: 1, TokenRef: tokencrypto.TelegramTokenRef{ID: settingsUnitRef(1).ID, Revision: 0}}},
	} {
		s, db := metadataUnitStore(nil)
		if _, err := s.Set(context.Background(), tc.rev, tc.md); err != ErrDeliveryMetadataInvalid || db.calls != 0 {
			t.Fatal("invalid Set reached SQL")
		}
	}
	for _, rev := range []int64{-1, math.MaxInt64} {
		s, db := metadataUnitStore(nil)
		if _, err := s.Clear(context.Background(), rev); err != ErrDeliveryMetadataInvalid || db.calls != 0 {
			t.Fatal("invalid Clear reached SQL")
		}
	}
}

func TestDeliveryMetadataSetCASWholeTuple(t *testing.T) {
	s, db := metadataUnitStore(func(out ...any) error { *out[0].(*int64) = 8; return nil })
	md := metadataUnitData()
	got, err := s.Set(context.Background(), 7, md)
	if err != nil || got != (DeliveryMetadataSnapshot{Revision: 8, Configured: true, TokenCurrent: true, Metadata: md}) {
		t.Fatal("wrong set result")
	}
	if !reflect.DeepEqual(db.args, []any{int64(7), md.ChatID, md.TokenRef.ID, md.TokenRef.Revision}) || !strings.Contains(db.sql, "id=$3 AND revision=$4") || !strings.Contains(db.sql, "singleton AND revision=$1") || db.calls != 1 {
		t.Fatal("CAS or exact pair not bound")
	}
}

func TestDeliveryMetadataClearRetainsMonotoneRevision(t *testing.T) {
	s, db := metadataUnitStore(func(out ...any) error { *out[0].(*int64) = 9; return nil })
	got, err := s.Clear(context.Background(), 8)
	if err != nil || got != (DeliveryMetadataSnapshot{Revision: 9}) || !reflect.DeepEqual(db.args, []any{int64(8)}) || !strings.Contains(db.sql, "chat_id=NULL, token_id=NULL, token_revision=NULL") || !strings.Contains(db.sql, "revision=revision+1") || strings.Contains(db.sql, "DELETE") {
		t.Fatal("clear lost CAS")
	}
}

func TestDeliveryMetadataWriteFailuresSafe(t *testing.T) {
	for _, tc := range []struct {
		name string
		row  metadataUnitRow
		want error
	}{
		{"conflict", func(...any) error { return pgx.ErrNoRows }, ErrDeliveryMetadataConflict},
		{"SQL failure", func(...any) error { return errors.New("synthetic secret URL") }, ErrDeliveryMetadataUnavailable},
		{"bad revision", func(out ...any) error { *out[0].(*int64) = 72; return nil }, ErrDeliveryMetadataUnavailable},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s, _ := metadataUnitStore(tc.row)
			if got, err := s.Set(context.Background(), 0, metadataUnitData()); err != tc.want || got != (DeliveryMetadataSnapshot{}) {
				t.Fatal("set failure not sanitized")
			}
			if got, err := s.Clear(context.Background(), 0); err != tc.want || got != (DeliveryMetadataSnapshot{}) {
				t.Fatal("clear failure not sanitized")
			}
		})
	}
}

func TestDeliveryMetadataCanceledAfterScan(t *testing.T) {
	for _, op := range []string{"Read", "Set", "Clear"} {
		t.Run(op, func(t *testing.T) {
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			s, _ := metadataUnitStore(func(out ...any) error {
				cancel()
				if len(out) == 1 {
					*out[0].(*int64) = 1
				} else {
					return metadataUnitReadRow(1, metadataUnitData(), true, true)(out...)
				}
				return nil
			})
			var err error
			switch op {
			case "Read":
				_, err = s.Read(ctx)
			case "Set":
				_, err = s.Set(ctx, 0, metadataUnitData())
			case "Clear":
				_, err = s.Clear(ctx, 0)
			}
			if err != context.Canceled {
				t.Fatal("late cancellation ignored")
			}
		})
	}
}

func TestDeliveryMetadataLoaderThroughRestoreBoundary(t *testing.T) {
	s, db := metadataUnitStore(metadataUnitReadRow(1, metadataUnitData(), true, true))
	b := restoreUnitNew(t, restoreUnitQueue(func() error { return nil }))
	v, err := b.Load(context.Background(), s.Loader)
	if err != nil || b.EnabledFor(v) {
		t.Fatal("metadata load enabled delivery")
	}
	if err := b.Enable(context.Background(), v); err != nil {
		t.Fatal(err)
	}
	v2, err := b.Load(context.Background(), s.Loader)
	if err != nil || v2 == v || b.EnabledFor(v) || b.EnabledFor(v2) {
		t.Fatal("identical read reused permission")
	}
	db.row = metadataUnitReadRow(1, metadataUnitData(), true, false)
	if got, err := b.Load(context.Background(), s.Loader); err != ErrDeliveryRestoreLoad || got != (DeliveryPairVersion{}) || b.EnabledFor(v2) {
		t.Fatal("stale metadata kept binding")
	}
}

func TestDeliveryMetadataFormattingRedacted(t *testing.T) {
	s, _ := metadataUnitStore(nil)
	snap := DeliveryMetadataSnapshot{Revision: 999, Configured: true, Metadata: metadataUnitData()}
	for _, value := range []any{s, snap} {
		for _, verb := range []string{"%v", "%+v", "%#v", "%s"} {
			got := fmt.Sprintf(verb, value)
			if !strings.Contains(got, "redacted") || strings.Contains(got, "7654321") || strings.Contains(got, settingsUnitRef(17).ID) {
				t.Fatal("metadata formatting leaked")
			}
		}
	}
}
