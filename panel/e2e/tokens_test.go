package e2e

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/db"
)

// issueToken writes an API token straight into the database as the schema
// owner. Test harness only: until TOTP (A2 step 4) the program refuses to
// create API tokens — a dangerous operation without a TOTP confirmation
// (ADR-0023, the owner's order of introduction) — and the tests check that
// refusal on the real binary. The token has the program's exact shape.
func issueToken(t *testing.T, ownerURL, admin, name, integration string, scopes ...string) (id, token string) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	raw := make([]byte, 32)
	if _, err := rand.Read(raw); err != nil {
		t.Fatal(err)
	}
	token = "mimas_api_" + base64.RawURLEncoding.EncodeToString(raw)
	sum := sha256.Sum256([]byte(token))
	pool, err := db.Open(ctx, ownerURL)
	if err != nil {
		t.Fatal(err)
	}
	defer pool.Close()
	var integ any
	if integration != "" {
		integ = integration
	}
	if err := pool.QueryRow(ctx, `INSERT INTO mimas.api_tokens (name, token_hash, scopes, created_by, expires_at, integration)
		SELECT $1, $2, $3, id, now() + interval '30 days', $4 FROM mimas.admins WHERE username = $5 RETURNING id`,
		name, sum[:], scopes, integ, admin).Scan(&id); err != nil {
		t.Fatal(err)
	}
	return id, token
}

// revokeToken revokes an API token in the database as the owner (harness).
func revokeToken(t *testing.T, ownerURL, id string) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	pool, err := db.Open(ctx, ownerURL)
	if err != nil {
		t.Fatal(err)
	}
	defer pool.Close()
	if _, err := pool.Exec(ctx, `UPDATE mimas.api_tokens SET revoked_at = now() WHERE id = $1`, id); err != nil {
		t.Fatal(err)
	}
}
