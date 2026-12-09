package main

import (
	"crypto/ed25519"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/1mishots/mimas/panel/internal/epochadvance"
)

// serve needs the recovery public key (ADR-0024 п. 4, decision В9-1-а):
// without it a restored panel could never move its nodes to a new epoch.
// The check comes before any connection, and -check-config reports it too.
func TestServeRequiresRecoveryPublicKey(t *testing.T) {
	dir := t.TempDir()
	url := filepath.Join(dir, "database-url")
	if err := os.WriteFile(url, []byte("postgres://app@127.0.0.1:1/none\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	base := fmt.Sprintf(`"listen":"127.0.0.1:8080","database_url_file":%q,"authorization_lease_ttl":"1h","kek_file":%q`, url, filepath.Join(dir, "kek"))
	without := filepath.Join(dir, "without.json")
	if err := os.WriteFile(without, []byte("{"+base+"}"), 0o600); err != nil {
		t.Fatal(err)
	}
	for _, args := range [][]string{{"serve", "-config", without}, {"serve", "-check-config", "-config", without}} {
		err := run(args)
		if err == nil || !strings.Contains(err.Error(), "recovery_public_key_file is required") {
			t.Errorf("%v: %v", args, err)
		}
	}
	// With the key, -check-config accepts the settings.
	key := filepath.Join(dir, "recovery.pub")
	public, _, _ := ed25519.GenerateKey(nil)
	if err := os.WriteFile(key, []byte(epochadvance.FormatPublicKey(public)+"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	with := filepath.Join(dir, "with.json")
	if err := os.WriteFile(with, []byte(fmt.Sprintf("{%s,\"recovery_public_key_file\":%q}", base, key)), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := run([]string{"serve", "-check-config", "-config", with}); err != nil {
		t.Fatalf("serve -check-config with the key: %v", err)
	}
}
