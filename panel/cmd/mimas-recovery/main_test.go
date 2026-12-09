package main

import (
	"bufio"
	"bytes"
	"crypto/ed25519"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/epochadvance"
)

const testPassword = "correct horse battery"

var testNow = time.Date(2026, 12, 9, 10, 0, 0, 0, time.UTC)

func init() {
	// A low scrypt cost keeps the tests fast; TestKeyFileUsesStrongScrypt
	// checks the real cost with the value restored.
	testWorkFactor = 10
}

type result struct {
	code           int
	stdout, stderr string
}

// runCLI runs the tool with stdin as the answers to the password prompts
// (not a terminal: one line per answer).
func runCLI(t *testing.T, stdin string, args ...string) result {
	t.Helper()
	var stdout, stderr bytes.Buffer
	c := &cli{stdin: bufio.NewReader(strings.NewReader(stdin)), stdout: &stdout, stderr: &stderr,
		now: func() time.Time { return testNow }}
	code := c.run(args)
	return result{code, stdout.String(), stderr.String()}
}

func keygen(t *testing.T, dir string) (key, public string) {
	t.Helper()
	key, public = filepath.Join(dir, "recovery.key"), filepath.Join(dir, "recovery.pub")
	r := runCLI(t, testPassword+"\n"+testPassword+"\n", "keygen", "-out", key, "-public-out", public)
	if r.code != 0 {
		t.Fatalf("keygen: %d %s", r.code, r.stderr)
	}
	return key, public
}

func signArgs(key, out string) []string {
	return []string{"sign", "-key", key, "-panel-id", strings.Repeat("ab", 32),
		"-restore-id", "0b7c3a52-1f2e-4d6a-9c1b-2e3f4a5b6c7d", "-backup-sha256", strings.Repeat("cd", 32),
		"-from-epoch", "3", "-to-epoch", "5", "-reason", "restore after the disk loss", "-out", out}
}

func TestKeygenWritesEncryptedKeyAndPublicKey(t *testing.T) {
	dir := t.TempDir()
	key, public := keygen(t, dir)
	raw, err := os.ReadFile(key)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.HasPrefix(raw, []byte("age-encryption.org/v1\n-> scrypt ")) {
		t.Fatalf("the key file is not an age file under a password: %q", raw[:min(len(raw), 40)])
	}
	if bytes.Contains(raw, []byte(keyHeader)) {
		t.Fatal("the key is stored in plain text")
	}
	if runtime.GOOS != "windows" {
		info, err := os.Stat(key)
		if err != nil || info.Mode().Perm() != 0o600 {
			t.Fatalf("key file mode %v %v", info.Mode(), err)
		}
	}
	text, err := os.ReadFile(public)
	if err != nil {
		t.Fatal(err)
	}
	pub, err := epochadvance.ParsePublicKey(string(text))
	if err != nil {
		t.Fatal(err)
	}
	// The public key is also printed, and public-key reads the same one back.
	r := runCLI(t, testPassword+"\n", "public-key", "-key", key)
	if r.code != 0 || strings.TrimSpace(r.stdout) != epochadvance.FormatPublicKey(pub) {
		t.Fatalf("public-key: %d %q %s", r.code, r.stdout, r.stderr)
	}
}

// The real scrypt cost: 2^18 (age's default), so a stolen file is slow to
// guess. Tests lower it only through testWorkFactor.
func TestKeyFileUsesStrongScrypt(t *testing.T) {
	saved := testWorkFactor
	testWorkFactor = 0
	defer func() { testWorkFactor = saved }()
	dir := t.TempDir()
	key := filepath.Join(dir, "recovery.key")
	if r := runCLI(t, testPassword+"\n"+testPassword+"\n", "keygen", "-out", key); r.code != 0 {
		t.Fatalf("keygen: %s", r.stderr)
	}
	raw, err := os.ReadFile(key)
	if err != nil {
		t.Fatal(err)
	}
	m := regexp.MustCompile(`(?m)^-> scrypt \S+ ([0-9]+)$`).FindSubmatch(raw)
	if m == nil {
		t.Fatalf("no scrypt stanza in %q", raw[:min(len(raw), 80)])
	}
	if logN, _ := strconv.Atoi(string(m[1])); logN < 18 {
		t.Fatalf("scrypt work factor 2^%d, want at least 2^18", logN)
	}
}

func TestKeygenRefusesWeakOrMismatchedPassword(t *testing.T) {
	dir := t.TempDir()
	for name, stdin := range map[string]string{
		"mismatch":  testPassword + "\n" + testPassword + "x\n",
		"too short": "short pass\nshort pass\n",
		"empty":     "\n\n",
		"no answer": "",
	} {
		key := filepath.Join(dir, name+".key")
		r := runCLI(t, stdin, "keygen", "-out", key)
		if r.code == 0 {
			t.Errorf("%s: accepted", name)
		}
		if _, err := os.Stat(key); !os.IsNotExist(err) {
			t.Errorf("%s: a key file was left: %v", name, err)
		}
	}
}

// A key file is never overwritten: losing the old key would leave every node
// unable to accept an advance.
func TestKeygenNeverOverwrites(t *testing.T) {
	dir := t.TempDir()
	key := filepath.Join(dir, "recovery.key")
	if err := os.WriteFile(key, []byte("old"), 0o600); err != nil {
		t.Fatal(err)
	}
	if r := runCLI(t, testPassword+"\n"+testPassword+"\n", "keygen", "-out", key); r.code == 0 {
		t.Fatal("an existing key file was overwritten")
	}
	if b, _ := os.ReadFile(key); string(b) != "old" {
		t.Fatalf("the existing file changed: %q", b)
	}
	// Nor the public key file; and the key is not left half-made.
	public := filepath.Join(dir, "recovery.pub")
	if err := os.WriteFile(public, []byte("old"), 0o600); err != nil {
		t.Fatal(err)
	}
	fresh := filepath.Join(dir, "fresh.key")
	if r := runCLI(t, testPassword+"\n"+testPassword+"\n", "keygen", "-out", fresh, "-public-out", public); r.code == 0 {
		t.Fatal("an existing public key file was overwritten")
	}
	if b, _ := os.ReadFile(public); string(b) != "old" {
		t.Fatalf("the existing public key file changed: %q", b)
	}
	if _, err := os.Stat(fresh); !os.IsNotExist(err) {
		t.Fatalf("a key without its public key file was left: %v", err)
	}
	// The other way round: the key file exists, the public key file is new.
	// No public key is left for a key that was never written.
	newPublic := filepath.Join(dir, "new.pub")
	if r := runCLI(t, testPassword+"\n"+testPassword+"\n", "keygen", "-out", key, "-public-out", newPublic); r.code == 0 {
		t.Fatal("an existing key file was overwritten")
	}
	if _, err := os.Stat(newPublic); !os.IsNotExist(err) {
		t.Fatalf("a public key of an unwritten key was left: %v", err)
	}
}

func TestWrongPasswordDoesNotOpenKey(t *testing.T) {
	key, _ := keygen(t, t.TempDir())
	r := runCLI(t, "wrong password here\n", "public-key", "-key", key)
	if r.code == 0 || strings.Contains(r.stdout, "mimas-recovery-v1:") {
		t.Fatalf("a wrong password opened the key: %q", r.stdout)
	}
	out := filepath.Join(filepath.Dir(key), "advance.json")
	if r := runCLI(t, "wrong password here\n", signArgs(key, out)...); r.code == 0 {
		t.Fatal("sign with a wrong password")
	}
	if _, err := os.Stat(out); !os.IsNotExist(err) {
		t.Fatalf("an advance was written: %v", err)
	}
}

func TestSignWritesVerifiableAdvance(t *testing.T) {
	dir := t.TempDir()
	key, public := keygen(t, dir)
	out := filepath.Join(dir, "advance.json")
	r := runCLI(t, testPassword+"\n", signArgs(key, out)...)
	if r.code != 0 {
		t.Fatalf("sign: %d %s", r.code, r.stderr)
	}
	// What is being signed is shown before the password is asked.
	for _, want := range []string{"from_epoch: 3", "to_epoch:   5", "0b7c3a52-1f2e-4d6a-9c1b-2e3f4a5b6c7d"} {
		if !strings.Contains(r.stderr, want) {
			t.Errorf("summary lacks %q:\n%s", want, r.stderr)
		}
	}
	signed, err := os.ReadFile(out)
	if err != nil {
		t.Fatal(err)
	}
	text, _ := os.ReadFile(public)
	pub, _ := epochadvance.ParsePublicKey(string(text))
	a, err := epochadvance.Verify(pub, signed, testNow)
	if err != nil {
		t.Fatal(err)
	}
	if a.FromEpoch != 3 || a.ToEpoch != 5 || a.Reason != "restore after the disk loss" || a.PanelID != strings.Repeat("ab", 32) ||
		a.BackupSHA256 != strings.Repeat("cd", 32) || a.RestoreID != "0b7c3a52-1f2e-4d6a-9c1b-2e3f4a5b6c7d" {
		t.Fatalf("signed %+v", a)
	}
	// Valid for 24 hours from now by default (owner decision В18-а).
	if a.IssuedAt != "2026-12-09T10:00:00Z" || a.NotAfter != "2026-12-10T10:00:00Z" {
		t.Fatalf("validity %s - %s", a.IssuedAt, a.NotAfter)
	}
	// verify shows the same advance.
	v := runCLI(t, "", "verify", "-public-key", public, "-in", out)
	if v.code != 0 || !strings.Contains(v.stdout, "to_epoch:   5") {
		t.Fatalf("verify: %d %s %s", v.code, v.stdout, v.stderr)
	}
}

// Each signature carries its own random nonce: two signatures of the same
// values are two different advances, and the panel accepts a nonce once.
func TestSignUsesFreshNonce(t *testing.T) {
	dir := t.TempDir()
	key, public := keygen(t, dir)
	text, _ := os.ReadFile(public)
	pub, _ := epochadvance.ParsePublicKey(string(text))
	nonces := map[string]bool{}
	for i := range 3 {
		out := filepath.Join(dir, "advance"+strconv.Itoa(i)+".json")
		if r := runCLI(t, testPassword+"\n", signArgs(key, out)...); r.code != 0 {
			t.Fatalf("sign: %s", r.stderr)
		}
		signed, _ := os.ReadFile(out)
		a, err := epochadvance.Verify(pub, signed, testNow)
		if err != nil {
			t.Fatal(err)
		}
		nonces[a.Nonce] = true
	}
	if len(nonces) != 3 {
		t.Fatalf("nonces repeat: %v", nonces)
	}
}

func TestSignValidity(t *testing.T) {
	dir := t.TempDir()
	key, public := keygen(t, dir)
	text, _ := os.ReadFile(public)
	pub, _ := epochadvance.ParsePublicKey(string(text))
	out := filepath.Join(dir, "short.json")
	if r := runCLI(t, testPassword+"\n", append(signArgs(key, out), "-valid", "2h")...); r.code != 0 {
		t.Fatalf("sign: %s", r.stderr)
	}
	signed, _ := os.ReadFile(out)
	a, err := epochadvance.Verify(pub, signed, testNow)
	if err != nil || a.NotAfter != "2026-12-09T12:00:00Z" {
		t.Fatalf("validity 2h: %+v %v", a, err)
	}
	for _, valid := range []string{"25h", "0s", "-1h", "1m"} {
		out := filepath.Join(dir, "v"+valid+".json")
		if r := runCLI(t, testPassword+"\n", append(signArgs(key, out), "-valid", valid)...); r.code == 0 {
			t.Errorf("validity %s accepted", valid)
		}
	}
}

func TestSignRefusesBadValuesBeforePassword(t *testing.T) {
	dir := t.TempDir()
	key, _ := keygen(t, dir)
	for name, change := range map[string][2]string{
		"to below from":   {"-to-epoch", "3"},
		"bad restore id":  {"-restore-id", "not-a-uuid"},
		"bad panel id":    {"-panel-id", "ab"},
		"bad backup hash": {"-backup-sha256", "CD"},
		"empty reason":    {"-reason", ""},
	} {
		out := filepath.Join(dir, strings.ReplaceAll(name, " ", "_")+".json")
		args := signArgs(key, out)
		for i := range args {
			if args[i] == change[0] {
				args[i+1] = change[1]
			}
		}
		// No password is given: the values are refused before it is asked.
		r := runCLI(t, "", args...)
		if r.code == 0 || strings.Contains(r.stderr, "Password") {
			t.Errorf("%s: code %d, stderr %s", name, r.code, r.stderr)
		}
		if _, err := os.Stat(out); !os.IsNotExist(err) {
			t.Errorf("%s: file written", name)
		}
	}
}

func TestSignNeverOverwrites(t *testing.T) {
	dir := t.TempDir()
	key, _ := keygen(t, dir)
	out := filepath.Join(dir, "advance.json")
	if err := os.WriteFile(out, []byte("old"), 0o600); err != nil {
		t.Fatal(err)
	}
	// Refused before the password is asked.
	if r := runCLI(t, "", signArgs(key, out)...); r.code == 0 || strings.Contains(r.stderr, "Password") {
		t.Fatalf("an existing file: code %d, stderr %s", r.code, r.stderr)
	}
	if b, _ := os.ReadFile(out); string(b) != "old" {
		t.Fatalf("the existing file changed: %q", b)
	}
}

func TestVerifyRefusesAnotherKeyAndExpiry(t *testing.T) {
	dir := t.TempDir()
	key, _ := keygen(t, dir)
	out := filepath.Join(dir, "advance.json")
	if r := runCLI(t, testPassword+"\n", signArgs(key, out)...); r.code != 0 {
		t.Fatalf("sign: %s", r.stderr)
	}
	other := filepath.Join(dir, "other.pub")
	_, priv, _ := ed25519.GenerateKey(nil)
	if err := os.WriteFile(other, []byte(epochadvance.FormatPublicKey(priv.Public().(ed25519.PublicKey))+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if r := runCLI(t, "", "verify", "-public-key", other, "-in", out); r.code == 0 {
		t.Fatal("verified with another key")
	}
	var stdout, stderr bytes.Buffer
	c := &cli{stdin: bufio.NewReader(strings.NewReader("")), stdout: &stdout, stderr: &stderr,
		now: func() time.Time { return testNow.Add(25 * time.Hour) }}
	if c.run([]string{"verify", "-public-key", filepath.Join(dir, "recovery.pub"), "-in", out}) == 0 {
		t.Fatal("an expired advance verified")
	}
}

func TestPasswordLineEnds(t *testing.T) {
	// A Windows console or a piped file may end lines with CR LF.
	dir := t.TempDir()
	key := filepath.Join(dir, "recovery.key")
	if r := runCLI(t, testPassword+"\r\n"+testPassword+"\r\n", "keygen", "-out", key); r.code != 0 {
		t.Fatalf("keygen: %s", r.stderr)
	}
	if r := runCLI(t, testPassword+"\n", "public-key", "-key", key); r.code != 0 {
		t.Fatalf("the password with CR LF differs from the one without: %s", r.stderr)
	}
}

func TestUsage(t *testing.T) {
	for _, args := range [][]string{nil, {"unknown"}, {"keygen"}, {"sign", "-key", "x"}, {"verify"}, {"public-key"}} {
		if r := runCLI(t, "", args...); r.code != 2 {
			t.Errorf("%v: code %d", args, r.code)
		}
	}
}
