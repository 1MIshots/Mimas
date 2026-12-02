package api

import (
	"os"
	"path/filepath"
	"sync"
	"testing"

	"github.com/jackc/pgx/v5/pgxpool"

	panelcrypto "github.com/1mishots/mimas/panel/internal/crypto"
)

var (
	kekOnce sync.Once
	testKEK panelcrypto.Key
	kekErr  error
)

// testKeys opens the key ring of a test database with one KEK per test
// binary; the login counters need it (ADR-0028).
func testKeys(t *testing.T, pool *pgxpool.Pool) *panelcrypto.Ring {
	t.Helper()
	kekOnce.Do(func() {
		dir, err := os.MkdirTemp("", "mimas-api-kek-")
		if err != nil {
			kekErr = err
			return
		}
		defer os.RemoveAll(dir)
		file := filepath.Join(dir, "kek")
		if kekErr = panelcrypto.InitKeyFile(file); kekErr != nil {
			return
		}
		testKEK, kekErr = panelcrypto.LoadKeyFile(file)
	})
	if kekErr != nil {
		t.Fatal(kekErr)
	}
	ring, err := panelcrypto.Open(testCtx(t), pool, testKEK)
	if err != nil {
		t.Fatal(err)
	}
	return ring
}
