package schema

import (
	"errors"
	"github.com/1mishots/mimas/panel/internal/dbtest"
	"testing"
)

func TestKeyRegistryRightsAreRepairedOnUpgrade(t *testing.T) {
	d := dbtest.Fresh(t)
	if err := upToForTests(ctx(t), d.OwnerURL, 17); err != nil {
		t.Fatal(err)
	}
	owner := openAs(t, d.OwnerURL)
	if _, err := owner.Exec(ctx(t), `GRANT DELETE,TRUNCATE ON mimas.encryption_keys,mimas.keyring_control TO mimas_app;
 INSERT INTO mimas.keyring_control(singleton,wrapped_check) VALUES(true,decode(repeat('00',28),'hex'))`); err != nil {
		t.Fatal(err)
	}
	if _, err := Migrate(ctx(t), d.OwnerURL); err != nil {
		t.Fatal(err)
	}
	app := openAs(t, d.AppURL)
	var allowed bool
	var count int
	if err := app.QueryRow(ctx(t), `SELECT has_table_privilege('mimas.encryption_keys','DELETE') OR has_table_privilege('mimas.keyring_control','DELETE') OR has_table_privilege('mimas.encryption_keys','TRUNCATE') OR has_table_privilege('mimas.keyring_control','TRUNCATE'), (SELECT count(*) FROM mimas.keyring_control)`).Scan(&allowed, &count); err != nil {
		t.Fatal(err)
	}
	if allowed || count != 1 {
		t.Fatalf("upgrade: dangerous rights %v, control rows %d", allowed, count)
	}
}

func TestServeRefusesAccidentalDeleteGrantOnKeyTables(t *testing.T) {
	for _, table := range []string{"encryption_keys", "keyring_control"} {
		t.Run(table, func(t *testing.T) {
			d := withRoles(t)
			if err := execAs(t, d.OwnerURL, "GRANT DELETE ON mimas."+ident(table)+" TO "+ident(d.AppRole)); err != nil {
				t.Fatal(err)
			}
			if err := CheckApplicationRole(ctx(t), openAs(t, d.AppURL)); !errors.Is(err, ErrRole) {
				t.Fatalf("key deletion role accepted: %v", err)
			}
		})
	}
}
