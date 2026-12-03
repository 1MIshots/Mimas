package backup

import (
	"bytes"
	"context"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

func TestDumpCredentialsStayInPrivateFiles(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("PGPASSWORD", "inherited-password-marker")
	t.Setenv("PGOPTIONS", "unwanted-option")
	env, err := connectionFiles("postgres://db_owner:p%3Aa%5Css@127.0.0.1:15438/mimas?sslmode=verify-full&sslrootcert=%2Froot%2Fca.pem", dir)
	if err != nil {
		t.Fatal(err)
	}
	joined := strings.Join(env, "\n")
	if strings.Contains(joined, "p:a") || strings.Contains(joined, "inherited-password-marker") || strings.Contains(joined, "PGPASSWORD=") || strings.Contains(joined, "PGOPTIONS=") {
		t.Fatal("database credentials/options escaped into child environment")
	}
	service, err := os.ReadFile(filepath.Join(dir, "pg-service"))
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Contains(service, []byte("sslmode=verify-full")) || !bytes.Contains(service, []byte("sslrootcert=/root/ca.pem")) || bytes.Contains(service, []byte("p:a")) {
		t.Fatal("service changed TLS policy or contains a password")
	}
	pass, err := os.ReadFile(filepath.Join(dir, "pg-pass"))
	if err != nil {
		t.Fatal(err)
	}
	if string(pass) != "127.0.0.1:15438:mimas:db_owner:p\\:a\\\\ss\n" {
		t.Fatal("password file is not correctly escaped")
	}
	for _, name := range []string{"pg-pass", "pg-service"} {
		info, err := os.Stat(filepath.Join(dir, name))
		if err != nil {
			t.Fatal(err)
		}
		if runtime.GOOS != "windows" && info.Mode().Perm() != 0600 {
			t.Fatal("private connection file is exposed")
		}
	}
	for _, raw := range []string{"postgres://db_owner:secret%0Aline@127.0.0.1/db?sslmode=disable", "postgres://db_owner:secret@127.0.0.1/db?sslmode=disable&unknown=secret", "not-a-url-secret"} {
		if _, err := connectionFiles(raw, t.TempDir()); err == nil || strings.Contains(err.Error(), "secret") {
			t.Fatal("invalid connection accepted or secret included in error")
		}
	}
}

func TestDumpStagesOnlyCiphertextAndRejectsFailedCommands(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("shell fixture; product target is Linux")
	}
	for _, bad := range []bool{false, true} {
		dir := t.TempDir()
		program := filepath.Join(dir, "pg-dump-fixture")
		body := "#!/bin/sh\nif [ \"$1\" = \"--version\" ]; then echo 'pg_dump (PostgreSQL) 18.7'; exit; fi\nprintf 'PGDMP-plaintext-marker'\n"
		if bad {
			body += "echo 'password-marker' >&2\nexit 1\n"
		}
		if err := os.WriteFile(program, []byte(body), 0700); err != nil {
			t.Fatal(err)
		}
		stage := t.TempDir()
		part, err := stageDump(t.Context(), program, "postgres://db_owner:p@127.0.0.1/db?sslmode=disable", "00000003-1", stage)
		if bad {
			if err == nil || strings.Contains(err.Error(), "password-marker") {
				t.Fatal("failed dump accepted or stderr leaked")
			}
			continue
		}
		if err != nil {
			t.Fatal(err)
		}
		r, err := part.Open()
		if err != nil {
			t.Fatal(err)
		}
		data, err := io.ReadAll(r)
		r.Close()
		if err != nil || string(data) != "PGDMP-plaintext-marker" || part.Size != int64(len(data)) {
			t.Fatalf("staging round trip failed: %v", err)
		}
		entries, _ := os.ReadDir(stage)
		for _, entry := range entries {
			data, err := os.ReadFile(filepath.Join(stage, entry.Name()))
			if err != nil {
				t.Fatal(err)
			}
			if bytes.Contains(data, []byte("PGDMP-plaintext-marker")) {
				t.Fatal("plaintext dump left on disk")
			}
		}
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := stageDump(ctx, "pg_dump", "postgres://db_owner:p@127.0.0.1/db?sslmode=disable", "s", t.TempDir()); err == nil {
		t.Fatal("cancelled dump succeeded")
	}
}

func TestDumpRejectsClientVersionMismatchAndNonCustomOutput(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("shell fixture; product target is Linux")
	}
	for _, tc := range []struct{ name, version, output string }{
		{"old-client", "17.8", "PGDMP-data"},
		{"future-client", "19.1", "PGDMP-data"},
		{"not-custom", "18.7", "plain SQL output"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			program := filepath.Join(t.TempDir(), "pg-dump-fixture")
			body := "#!/bin/sh\nif [ \"$1\" = \"--version\" ]; then echo 'pg_dump (PostgreSQL) " + tc.version + "'; exit; fi\nprintf '" + tc.output + "'\n"
			if err := os.WriteFile(program, []byte(body), 0700); err != nil {
				t.Fatal(err)
			}
			if _, err := stageDump(t.Context(), program, "postgres://db_owner:p@127.0.0.1/db?sslmode=disable", "snapshot", t.TempDir()); err == nil {
				t.Fatal("wrong client or non-custom dump accepted")
			}
		})
	}
}

func TestDumpDoesNotSilentlyDropInheritedTLSPolicy(t *testing.T) {
	for _, name := range []string{"PGSSLROOTCERT", "PGSSLMODE", "PGSERVICE"} {
		t.Run(name, func(t *testing.T) {
			t.Setenv(name, "inherited-policy-marker")
			if _, err := connectionFiles("postgres://db_owner:p@127.0.0.1/db?sslmode=require", t.TempDir()); err == nil || strings.Contains(err.Error(), "inherited-policy-marker") {
				t.Fatal("pgx TLS/service environment would differ from pg_dump")
			}
		})
	}
}
