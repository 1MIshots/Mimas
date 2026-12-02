package schema

import (
	"context"
	"errors"
	"fmt"
	"strings"

	"github.com/1mishots/mimas/panel/internal/keypurpose"
	"github.com/jackc/pgx/v5/pgxpool"
)

// CheckColumnClasses checks the explicit registry, not guesses from column
// names. A new migration must classify its columns before serve can start.
func CheckColumnClasses(ctx context.Context, pool *pgxpool.Pool) error {
	rows, err := pool.Query(ctx, `SELECT c.relname,a.attname,a.atttypid='bytea'::regtype,coalesce(col_description(c.oid,a.attnum),''),
  EXISTS(SELECT 1 FROM pg_index i JOIN pg_attribute p ON p.attrelid=i.indrelid AND p.attnum=ANY(i.indkey)
   WHERE i.indrelid=c.oid AND i.indisprimary AND p.atthasdef),
  EXISTS(SELECT 1 FROM pg_index i JOIN pg_attribute p ON p.attrelid=i.indrelid AND p.attnum=ANY(i.indkey)
   WHERE i.indrelid=c.oid AND i.indisprimary AND cardinality(i.indkey)=1 AND p.atttypid='uuid'::regtype),
  EXISTS(SELECT 1 FROM pg_trigger t JOIN pg_proc f ON f.oid=t.tgfoid JOIN pg_namespace fn ON fn.oid=f.pronamespace
   WHERE t.tgrelid=c.oid AND NOT t.tgisinternal AND t.tgenabled='O' AND f.proname='check_encrypted_envelope' AND fn.nspname='mimas'
   AND t.tgtype&1=1 AND t.tgtype&2=2 AND t.tgtype&4=4 AND t.tgtype&16=16
   AND encode(t.tgargs,'hex')=encode(convert_to(a.attname,'UTF8')||decode('00','hex')||convert_to(substring(col_description(c.oid,a.attnum) from 34),'UTF8')||decode('00','hex'),'hex'))
  FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace JOIN pg_attribute a ON a.attrelid=c.oid
  WHERE n.nspname='mimas' AND c.relkind IN ('r','p') AND a.attnum>0 AND NOT a.attisdropped ORDER BY c.relname,a.attnum`)
	if err != nil {
		return errors.New("cannot check column classes")
	}
	defer rows.Close()
	count := 0
	for rows.Next() {
		var table, column, class string
		var binary, defaultPK, uuidPK, trigger bool
		if err := rows.Scan(&table, &column, &binary, &class, &defaultPK, &uuidPK, &trigger); err != nil {
			return err
		}
		count++
		valid := class == "mimas:class=public" || class == "mimas:class=secret-hash"
		if class == "mimas:class=key-wrapped" {
			valid = table == "encryption_keys" && column == "wrapped" && binary
		}
		if strings.HasPrefix(class, "mimas:class=secret-encrypted;dek=") {
			purpose := strings.TrimPrefix(class, "mimas:class=secret-encrypted;dek=")
			known := false
			for _, p := range keypurpose.List() {
				if p == purpose {
					known = true
				}
			}
			valid = known && binary && !defaultPK && uuidPK && trigger
		}
		if !valid {
			return fmt.Errorf("invalid column class or encryption guard: mimas.%s.%s", table, column)
		}
	}
	if rows.Err() != nil {
		return rows.Err()
	}
	if count == 0 {
		return errors.New("column registry is empty")
	}
	return nil
}
