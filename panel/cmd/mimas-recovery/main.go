// mimas-recovery is the administrator's offline tool for the recovery key
// (ADR-0024 п. 4). It never runs on the panel's server: the panel has only
// the public key, so it cannot raise the control epoch by itself.
//
//	mimas-recovery keygen -out recovery.key [-public-out recovery.pub]
//	    Creates an Ed25519 recovery key. The private key is written to a new
//	    file, encrypted with age under a password asked twice; the public key
//	    is printed (and written to -public-out). Keep copies of the key file
//	    offline (R15); without it no node accepts a new epoch after a restore.
//	mimas-recovery public-key -key recovery.key
//	    Prints the public key of a key file.
//	mimas-recovery sign -key recovery.key -panel-id … -restore-id … \
//	    -backup-sha256 … -from-epoch N -to-epoch M -reason "…" -out advance.json
//	    Signs an EpochAdvance for one restore, valid for -valid (24h at most,
//	    the default).
//	mimas-recovery verify -public-key recovery.pub -in advance.json
//	    Checks a signed EpochAdvance and shows what it says.
//
// Passwords are read from the terminal without echo. When standard input is
// not a terminal, each password is one line of it.
package main

import (
	"bufio"
	"bytes"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"regexp"
	"strings"
	"time"
	"unicode/utf8"

	"filippo.io/age"

	"github.com/1mishots/mimas/panel/internal/epochadvance"
)

const (
	// keyHeader starts the plain text inside the encrypted key file.
	keyHeader = "mimas-recovery-key-v1\n"
	// workFactor is the scrypt cost 2^18 of the key file (age's default).
	workFactor = 18
	// minPassword is the shortest password in characters.
	minPassword  = 12
	maxKeyFile   = 4096
	maxPublicKey = 256
)

// testWorkFactor, when not zero, replaces workFactor in tests.
var testWorkFactor int

var keyText = regexp.MustCompile(`^mimas-recovery-key-v1\n([A-Za-z0-9+/]{43}=)\n$`)

func main() {
	c := &cli{stdin: bufio.NewReader(os.Stdin), stdout: os.Stdout, stderr: os.Stderr, now: time.Now,
		hidden: stdinTerminal()}
	os.Exit(c.run(os.Args[1:]))
}

type cli struct {
	stdin          *bufio.Reader
	stdout, stderr io.Writer
	now            func() time.Time
	// hidden: standard input is a terminal; passwords are read without echo.
	hidden bool
}

func (c *cli) run(args []string) int {
	if len(args) == 0 {
		return c.usage()
	}
	var err error
	switch args[0] {
	case "keygen":
		err = c.keygen(args[1:])
	case "public-key":
		err = c.publicKey(args[1:])
	case "sign":
		err = c.sign(args[1:])
	case "verify":
		err = c.verify(args[1:])
	default:
		return c.usage()
	}
	var usage usageError
	switch {
	case errors.As(err, &usage):
		fmt.Fprintln(c.stderr, "mimas-recovery:", err)
		return 2
	case err != nil:
		fmt.Fprintln(c.stderr, "mimas-recovery:", err)
		return 1
	}
	return 0
}

type usageError string

func (e usageError) Error() string { return string(e) }

func (c *cli) usage() int {
	fmt.Fprintln(c.stderr, "usage: mimas-recovery keygen|public-key|sign|verify [flags]; -h after a command lists its flags")
	return 2
}

func (c *cli) flags(name string) *flag.FlagSet {
	fs := flag.NewFlagSet("mimas-recovery "+name, flag.ContinueOnError)
	fs.SetOutput(c.stderr)
	return fs
}

func parse(fs *flag.FlagSet, args []string, required ...string) error {
	if err := fs.Parse(args); err != nil {
		return usageError(err.Error())
	}
	if fs.NArg() > 0 {
		return usageError("unexpected arguments: " + strings.Join(fs.Args(), " "))
	}
	for _, name := range required {
		if fs.Lookup(name).Value.String() == "" {
			return usageError("-" + name + " is required")
		}
	}
	return nil
}

func (c *cli) keygen(args []string) error {
	fs := c.flags("keygen")
	out := fs.String("out", "", "new file for the encrypted private key")
	publicOut := fs.String("public-out", "", "new file for the public key (optional)")
	if err := parse(fs, args, "out"); err != nil {
		return err
	}
	fmt.Fprintln(c.stderr, "The key file is protected by a password. Without the password the key cannot be used.")
	password, err := c.password("Password: ")
	if err != nil {
		return err
	}
	if utf8.RuneCountInString(password) < minPassword {
		return fmt.Errorf("the password must be at least %d characters", minPassword)
	}
	again, err := c.password("Password again: ")
	if err != nil {
		return err
	}
	if again != password {
		return errors.New("the passwords differ; nothing was written")
	}
	public, private, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		return err
	}
	text := epochadvance.FormatPublicKey(public) + "\n"
	// The public key file first: if it cannot be created, no key is left
	// whose public half nobody wrote down.
	if *publicOut != "" {
		if err := createFile(*publicOut, []byte(text), 0o644); err != nil {
			return err
		}
	}
	sealed, err := sealKey(private.Seed(), password)
	if err != nil {
		return err
	}
	if err := createFile(*out, sealed, 0o600); err != nil {
		if *publicOut != "" {
			os.Remove(*publicOut)
		}
		return err
	}
	fmt.Fprint(c.stdout, text)
	fmt.Fprintln(c.stderr, "Created "+*out+". Copy it to two offline media now (R15) and keep the password apart from them.")
	return nil
}

func (c *cli) publicKey(args []string) error {
	fs := c.flags("public-key")
	keyFile := fs.String("key", "", "encrypted private key file")
	if err := parse(fs, args, "key"); err != nil {
		return err
	}
	key, err := c.openKey(*keyFile)
	if err != nil {
		return err
	}
	fmt.Fprintln(c.stdout, epochadvance.FormatPublicKey(key.Public().(ed25519.PublicKey)))
	return nil
}

func (c *cli) sign(args []string) error {
	fs := c.flags("sign")
	keyFile := fs.String("key", "", "encrypted private key file")
	panelID := fs.String("panel-id", "", "panel_id shown by the panel")
	restoreID := fs.String("restore-id", "", "restore_id of this restore, shown by the panel")
	backupSHA := fs.String("backup-sha256", "", "SHA-256 of the restored copy")
	from := fs.Int64("from-epoch", 0, "the panel's current control epoch")
	to := fs.Int64("to-epoch", 0, "the new control epoch, above every known one")
	reason := fs.String("reason", "", "why the epoch is raised")
	valid := fs.Duration("valid", epochadvance.MaxValidity, "how long the advance may be uploaded")
	out := fs.String("out", "", "new file for the signed advance")
	if err := parse(fs, args, "key", "panel-id", "restore-id", "backup-sha256", "out"); err != nil {
		return err
	}
	// A validity under an hour leaves no time to upload it.
	if *valid < time.Hour || *valid > epochadvance.MaxValidity {
		return fmt.Errorf("-valid must be from 1h to %s", epochadvance.MaxValidity)
	}
	nonce := make([]byte, 16)
	if _, err := rand.Read(nonce); err != nil {
		return err
	}
	now := c.now().UTC().Truncate(time.Second)
	a := epochadvance.Advance{
		Type: epochadvance.Type, PanelID: *panelID, RestoreID: *restoreID, BackupSHA256: *backupSHA,
		FromEpoch: *from, ToEpoch: *to, Reason: *reason, Nonce: hex.EncodeToString(nonce),
		IssuedAt: now.Format(epochadvance.TimeLayout), NotAfter: now.Add(*valid).Format(epochadvance.TimeLayout),
	}
	// Every value is checked before the password is asked.
	if _, err := a.Canonical(); err != nil {
		return err
	}
	if _, err := os.Lstat(*out); err == nil {
		return fmt.Errorf("%s exists; choose a new file", *out)
	}
	fmt.Fprintln(c.stderr, "Signing this epoch advance:")
	describe(c.stderr, a)
	key, err := c.openKey(*keyFile)
	if err != nil {
		return err
	}
	signed, err := epochadvance.Sign(key, a)
	if err != nil {
		return err
	}
	if err := createFile(*out, append(signed, '\n'), 0o644); err != nil {
		return err
	}
	fmt.Fprintln(c.stderr, "Wrote "+*out+". Upload it to the panel before "+a.NotAfter+" (UTC).")
	return nil
}

func (c *cli) verify(args []string) error {
	fs := c.flags("verify")
	publicFile := fs.String("public-key", "", "recovery public key file")
	in := fs.String("in", "", "signed advance file")
	if err := parse(fs, args, "public-key", "in"); err != nil {
		return err
	}
	text, err := readLimited(*publicFile, maxPublicKey)
	if err != nil {
		return err
	}
	public, err := epochadvance.ParsePublicKey(string(text))
	if err != nil {
		return err
	}
	signed, err := readLimited(*in, epochadvance.MaxSize)
	if err != nil {
		return err
	}
	a, err := epochadvance.Verify(public, signed, c.now())
	if err != nil {
		return err
	}
	fmt.Fprintln(c.stdout, "The signature is valid.")
	describe(c.stdout, a)
	return nil
}

func describe(w io.Writer, a epochadvance.Advance) {
	fmt.Fprintf(w, "  panel_id:   %s\n  restore_id: %s\n  backup:     %s\n  from_epoch: %d\n  to_epoch:   %d\n"+
		"  valid:      %s - %s (UTC)\n  reason:     %s\n",
		a.PanelID, a.RestoreID, a.BackupSHA256, a.FromEpoch, a.ToEpoch, a.IssuedAt, a.NotAfter, a.Reason)
}

// password asks for one password: without echo on a terminal, otherwise
// one line of standard input.
func (c *cli) password(prompt string) (string, error) {
	fmt.Fprint(c.stderr, prompt)
	var line string
	var err error
	if c.hidden {
		line, err = readHidden(c.stdin)
	} else {
		line, err = c.stdin.ReadString('\n')
		if err == io.EOF && line != "" {
			err = nil
		}
	}
	// The typed line end is not echoed: end the prompt's line.
	fmt.Fprintln(c.stderr)
	if err != nil {
		return "", fmt.Errorf("reading the password: %w", err)
	}
	line = strings.TrimSuffix(strings.TrimSuffix(line, "\n"), "\r")
	if line == "" {
		return "", errors.New("an empty password")
	}
	return line, nil
}

func (c *cli) openKey(path string) (ed25519.PrivateKey, error) {
	sealed, err := readLimited(path, maxKeyFile)
	if err != nil {
		return nil, err
	}
	password, err := c.password("Password of " + path + ": ")
	if err != nil {
		return nil, err
	}
	return openKey(sealed, password)
}

func sealKey(seed []byte, password string) ([]byte, error) {
	recipient, err := age.NewScryptRecipient(password)
	if err != nil {
		return nil, err
	}
	factor := workFactor
	if testWorkFactor != 0 {
		factor = testWorkFactor
	}
	recipient.SetWorkFactor(factor)
	var sealed bytes.Buffer
	w, err := age.Encrypt(&sealed, recipient)
	if err != nil {
		return nil, err
	}
	if _, err := io.WriteString(w, keyHeader+base64.StdEncoding.EncodeToString(seed)+"\n"); err != nil {
		return nil, err
	}
	if err := w.Close(); err != nil {
		return nil, err
	}
	return sealed.Bytes(), nil
}

func openKey(sealed []byte, password string) (ed25519.PrivateKey, error) {
	identity, err := age.NewScryptIdentity(password)
	if err != nil {
		return nil, err
	}
	r, err := age.Decrypt(bytes.NewReader(sealed), identity)
	if err != nil {
		return nil, errors.New("the key file does not open with this password")
	}
	plain, err := io.ReadAll(io.LimitReader(r, maxKeyFile))
	if err != nil {
		return nil, errors.New("the key file is damaged")
	}
	m := keyText.FindSubmatch(plain)
	if m == nil {
		return nil, errors.New("not a mimas-recovery key file")
	}
	seed, err := base64.StdEncoding.DecodeString(string(m[1]))
	if err != nil || len(seed) != ed25519.SeedSize {
		return nil, errors.New("not a mimas-recovery key file")
	}
	return ed25519.NewKeyFromSeed(seed), nil
}

// createFile writes a new file and never replaces an existing one.
func createFile(path string, data []byte, mode os.FileMode) error {
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, mode)
	if err != nil {
		return err
	}
	if _, err := f.Write(data); err != nil {
		f.Close()
		os.Remove(path)
		return err
	}
	if err := f.Sync(); err != nil {
		f.Close()
		os.Remove(path)
		return err
	}
	if err := f.Close(); err != nil {
		os.Remove(path)
		return err
	}
	return nil
}

func readLimited(path string, limit int64) ([]byte, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	data, err := io.ReadAll(io.LimitReader(f, limit+1))
	if err != nil {
		return nil, err
	}
	if int64(len(data)) > limit {
		return nil, fmt.Errorf("%s is larger than %d bytes", path, limit)
	}
	return data, nil
}
