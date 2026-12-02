package crypto

import (
	"context"
	"errors"
	"strings"

	"github.com/jackc/pgx/v5"
)

type encryptedColumn struct{ table, column, pk, purpose string }

func encryptedColumns(ctx context.Context, tx pgx.Tx) ([]encryptedColumn, error) {
	rows, err := tx.Query(ctx, `SELECT c.relname,a.attname,coalesce((SELECT pa.attname FROM pg_index i
  JOIN pg_attribute pa ON pa.attrelid=i.indrelid AND pa.attnum=ANY(i.indkey)
  WHERE i.indrelid=c.oid AND i.indisprimary AND cardinality(i.indkey)=1 AND pa.atttypid='uuid'::regtype),''),
  col_description(c.oid,a.attnum)
  FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace JOIN pg_attribute a ON a.attrelid=c.oid
  WHERE n.nspname='mimas' AND c.relkind IN ('r','p') AND a.attnum>0 AND NOT a.attisdropped
  AND col_description(c.oid,a.attnum) LIKE 'mimas:class=secret-encrypted;dek=%' ORDER BY c.relname,a.attname`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var cols []encryptedColumn
	for rows.Next() {
		var c encryptedColumn
		var class string
		if err := rows.Scan(&c.table, &c.column, &c.pk, &class); err != nil {
			return nil, err
		}
		c.purpose = strings.TrimPrefix(class, "mimas:class=secret-encrypted;dek=")
		if c.pk == "" || !validPurpose(c.purpose) {
			return nil, errors.New("encrypted column has invalid primary key or purpose")
		}
		cols = append(cols, c)
	}
	return cols, rows.Err()
}

// WriteSecret encrypts in Go before its single UPDATE. Only columns
// explicitly classified for this purpose are accepted; identifiers never
// come from interpolated user input. Creation of other row fields remains
// the owning service's job (e.g. the administrator exists before TOTP).
func (r *Ring) WriteSecret(ctx context.Context, where Location, plain []byte) error {
	if !where.valid() {
		return ErrCiphertext
	}
	return r.withKeys(ctx, func(tx pgx.Tx, keys []dataKey) error {
		cols, err := encryptedColumns(ctx, tx)
		if err != nil {
			return err
		}
		for _, col := range cols {
			if "mimas."+col.table != where.Table || col.column != where.Column || col.purpose != where.Purpose {
				continue
			}
			key, err := activeKey(keys, where.Purpose)
			if err != nil {
				return err
			}
			if err := reserveUse(ctx, tx, key.id); err != nil {
				return err
			}
			value, err := seal(key.key, key.id, where, plain)
			if err != nil {
				return err
			}
			tag, err := tx.Exec(ctx, `UPDATE `+pgx.Identifier{"mimas", col.table}.Sanitize()+` SET `+pgx.Identifier{col.column}.Sanitize()+`=$1 WHERE `+pgx.Identifier{col.pk}.Sanitize()+`=$2`, value, where.RowID)
			if err != nil {
				return errors.New("cannot store encrypted value")
			}
			if tag.RowsAffected() != 1 {
				return errors.New("secret row does not exist")
			}
			return nil
		}
		return errors.New("column is not classified for this encrypted purpose")
	})
}
