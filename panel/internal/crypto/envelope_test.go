package crypto

import (
	"bytes"
	"encoding/hex"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"testing"
)

func testKey(t *testing.T) Key {
	t.Helper()
	key, err := generateKey()
	if err != nil {
		t.Fatal(err)
	}
	return key
}

func testLocation() Location {
	return Location{Purpose: "totp-seed", Table: "mimas.admins", Column: "totp_seed", RowID: "12345678-1234-4234-8234-123456789abc"}
}

func TestEnvelopeBindsEveryContextFieldAndAuthenticatesEveryByte(t *testing.T) {
	key := testKey(t)
	id := "22345678-1234-4234-8234-123456789abc"
	where := testLocation()
	secret := []byte("test-secret-marker-should-never-be-sql")
	sealed, err := seal(key, id, where, secret)
	if err != nil {
		t.Fatal(err)
	}
	if len(sealed) != 16+12+len(secret)+16 || bytes.Contains(sealed, secret) {
		t.Fatal("invalid envelope")
	}
	opened, err := unseal(key, id, where, sealed)
	if err != nil || !bytes.Equal(opened, secret) {
		t.Fatalf("round trip: %v", err)
	}
	again, err := seal(key, id, where, secret)
	if err != nil || bytes.Equal(again, sealed) {
		t.Fatal("nonce reused")
	}
	for _, field := range []string{"purpose", "table", "column", "row"} {
		changed := where
		switch field {
		case "purpose":
			changed.Purpose = "integration-secret"
		case "table":
			changed.Table = "mimas.other"
		case "column":
			changed.Column = "other"
		case "row":
			changed.RowID = "32345678-1234-4234-8234-123456789abc"
		}
		if plain, err := unseal(key, id, changed, sealed); err == nil || plain != nil {
			t.Fatalf("accepted different %s", field)
		}
	}
	for i := range sealed {
		bad := bytes.Clone(sealed)
		bad[i] ^= 1
		if plain, err := unseal(key, id, where, bad); err == nil || plain != nil {
			t.Fatalf("accepted modified byte %d", i)
		}
	}
	otherID := "42345678-1234-4234-8234-123456789abc"
	forged := bytes.Clone(sealed)
	rawID, _ := uuidBytes(otherID)
	copy(forged[:16], rawID)
	if _, err := unseal(key, otherID, where, forged); err == nil {
		t.Fatal("key identity is not bound to AAD")
	}
	for n := 0; n < 44; n++ {
		if _, err := unseal(key, id, where, sealed[:n]); err == nil {
			t.Fatalf("accepted %d bytes", n)
		}
	}
	if _, err := unseal(testKey(t), id, where, sealed); err == nil {
		t.Fatal("accepted foreign key")
	}
	for _, bad := range []Location{{}, {Purpose: "unknown", Table: where.Table, Column: where.Column, RowID: where.RowID}, {Purpose: where.Purpose, Table: where.Table, Column: where.Column, RowID: "not-a-uuid"}} {
		if _, err := seal(key, id, bad, secret); err == nil {
			t.Fatal("accepted invalid context")
		}
	}
}

func TestEncryptionDoesNotPrintPlaintext(t *testing.T) {
	key := testKey(t)
	originalOut, originalErr := os.Stdout, os.Stderr
	read, write, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	os.Stdout, os.Stderr = write, write
	marker := []byte("test-secret-must-not-reach-process-output")
	t.Cleanup(func() {
		os.Stdout, os.Stderr = originalOut, originalErr
		_ = write.Close()
		out, err := io.ReadAll(read)
		_ = read.Close()
		if err != nil {
			t.Error(err)
		}
		if bytes.Contains(out, marker) {
			t.Error("plaintext was printed")
		}
	})
	if _, err := seal(key, "22345678-1234-4234-8234-123456789abc", testLocation(), marker); err != nil {
		t.Fatal(err)
	}
}

func TestAADIsUnambiguous(t *testing.T) {
	a, b := testLocation(), testLocation()
	a.Table, a.Column = "mimas.ab", "c"
	b.Table, b.Column = "mimas.a", "bc"
	if bytes.Equal(aad(a, "key"), aad(b, "key")) {
		t.Fatal("ambiguous AAD")
	}
	if !bytes.HasPrefix(aad(a, "key"), []byte("mimas-aad-v1")) {
		t.Fatal("missing domain")
	}
}

func TestWrappedKeysBindIdentityPurposeAndVersion(t *testing.T) {
	kek, dek := testKey(t), testKey(t)
	id := "22345678-1234-4234-8234-123456789abc"
	wrapped, err := encrypt(kek, wrapAAD(id, "totp-seed", 1), dek.value[:])
	if err != nil {
		t.Fatal(err)
	}
	for _, changed := range [][]byte{wrapAAD("32345678-1234-4234-8234-123456789abc", "totp-seed", 1), wrapAAD(id, "node-credential", 1), wrapAAD(id, "totp-seed", 2)} {
		if _, err := decrypt(kek, changed, wrapped); err == nil {
			t.Fatal("wrapped key context was not authenticated")
		}
	}
	if !bytes.HasPrefix(wrapAAD(id, "totp-seed", 1), []byte("mimas-keywrap-v1")) {
		t.Fatal("missing keywrap domain")
	}
}

func TestKeyFileIsExclusivePrivateAndNeverPrinted(t *testing.T) {
	path := filepath.Join(t.TempDir(), "kek")
	if err := InitKeyFile(path); err != nil {
		t.Fatal(err)
	}
	original, _ := os.ReadFile(path)
	if len(original) != 32 {
		t.Fatal("not a 256-bit KEK")
	}
	if err := os.Chmod(path, 0600); err != nil {
		t.Fatal(err)
	}
	if err := InitKeyFile(path); err == nil {
		t.Fatal("overwrote a key")
	}
	after, _ := os.ReadFile(path)
	if !bytes.Equal(original, after) {
		t.Fatal("changed existing key")
	}
	key, err := LoadKeyFile(path)
	if err != nil {
		t.Fatal(err)
	}
	printed := fmt.Sprintf("%s %v %+v %#v", key, key, key, key)
	if printed != "[redacted] [redacted] [redacted] [redacted]" {
		t.Fatalf("key was printed: %q", printed)
	}
	for _, verb := range []string{"%d", "%x", "%X", "%q", "%#v"} {
		if got := fmt.Sprintf(verb, key); got != "[redacted]" {
			t.Fatalf("key formatter failed for %s", verb)
		}
	}
	for _, n := range []int{0, 31, 33} {
		if err := os.Chmod(path, 0600); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, bytes.Repeat([]byte{1}, n), 0600); err != nil {
			t.Fatal(err)
		}
		if _, err := LoadKeyFile(path); err == nil {
			t.Fatalf("accepted key length %d", n)
		}
	}
	if runtime.GOOS != "windows" {
		_ = os.WriteFile(path, original, 0600)
		_ = os.Chmod(path, 0644)
		if _, err := LoadKeyFile(path); err == nil {
			t.Fatal("accepted public key file")
		}
	}
}

func TestUUIDCreatedBeforeEncryption(t *testing.T) {
	id, err := NewID()
	if err != nil {
		t.Fatal(err)
	}
	raw, err := uuidBytes(id)
	if err != nil || len(raw) != 16 || raw[6]>>4 != 4 || raw[8]>>6 != 2 {
		t.Fatalf("invalid UUID: %s %v", id, err)
	}
	other, _ := NewID()
	if id == other {
		t.Fatal("UUID reused")
	}
	if hex.EncodeToString(raw) == "00000000000000000000000000000000" {
		t.Fatal("zero UUID")
	}
}
