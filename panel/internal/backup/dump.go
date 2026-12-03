package backup

import (
	"context"
	"errors"
	"io"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"

	"filippo.io/age"
)

var ErrDump = errors.New("backup pg_dump failed; use a PostgreSQL 18 client and check the owner connection file")

// connectionFiles keeps credentials out of argv and the child environment.
func connectionFiles(rawURL, dir string) ([]string, error) {
	// TLS/service settings inherited by pgx must never disappear silently
	// from the sanitized libpq child. Put these policies in the URL file.
	for _, entry := range os.Environ() {
		name, value, _ := strings.Cut(entry, "=")
		name = strings.ToUpper(name)
		if value != "" && (strings.HasPrefix(name, "PGSSL") || strings.HasPrefix(name, "PGGSS") || strings.HasPrefix(name, "PGSERVICE") || name == "PGCHANNELBINDING" || name == "PGREQUIRESSL" || name == "PGREQUIREPEER" || name == "PGTARGETSESSIONATTRS" || name == "PGLOADBALANCEHOSTS") {
			return nil, ErrDump
		}
	}
	u, err := url.Parse(rawURL)
	if err != nil || (u.Scheme != "postgres" && u.Scheme != "postgresql") || u.Hostname() == "" || u.User == nil || u.User.Username() == "" || u.Path == "" || u.Fragment != "" {
		return nil, ErrDump
	}
	q, err := url.ParseQuery(u.RawQuery)
	if err != nil {
		return nil, ErrDump
	}
	// This explicit subset prevents pgx/libpq from interpreting a connection
	// differently. Unsupported options fail closed instead of being dropped.
	allowed := map[string]bool{"sslmode": true, "sslrootcert": true, "sslcert": true, "sslkey": true, "sslcrl": true, "sslcrldir": true, "sslsni": true, "ssl_min_protocol_version": true, "ssl_max_protocol_version": true, "channel_binding": true, "connect_timeout": true, "application_name": true}
	if q.Get("sslmode") == "" {
		return nil, ErrDump
	}
	for k, v := range q {
		if !allowed[k] || len(v) != 1 {
			return nil, ErrDump
		}
	}
	port := u.Port()
	if port == "" {
		port = "5432"
	}
	portNumber, err := strconv.Atoi(port)
	if err != nil || portNumber < 1 || portNumber > 65535 {
		return nil, ErrDump
	}
	password, _ := u.User.Password()
	values := map[string]string{"host": u.Hostname(), "port": port, "dbname": strings.TrimPrefix(u.Path, "/"), "user": u.User.Username()}
	for k, v := range q {
		values[k] = v[0]
	}
	for _, v := range values {
		if v == "" || strings.TrimSpace(v) != v || strings.ContainsAny(v, "\r\n\x00") {
			return nil, ErrDump
		}
	}
	if strings.ContainsAny(password, "\r\n\x00") || strings.Contains(u.Hostname(), ",") {
		return nil, ErrDump
	}
	var service strings.Builder
	service.WriteString("[mimas_backup]\n")
	keys := make([]string, 0, len(values))
	for k := range values {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	for _, k := range keys {
		service.WriteString(k + "=" + values[k] + "\n")
	}
	escape := strings.NewReplacer("\\", "\\\\", ":", "\\:")
	fields := []string{u.Hostname(), port, values["dbname"], u.User.Username(), password}
	for i := range fields {
		fields[i] = escape.Replace(fields[i])
	}
	for name, data := range map[string]string{"pg-service": service.String(), "pg-pass": strings.Join(fields, ":") + "\n"} {
		f, err := os.OpenFile(filepath.Join(dir, name), os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
		if err != nil {
			return nil, ErrDump
		}
		_, writeErr := io.WriteString(f, data)
		closeErr := f.Close()
		if writeErr != nil || closeErr != nil {
			return nil, ErrDump
		}
	}
	var env []string
	for _, v := range os.Environ() {
		name, _, _ := strings.Cut(v, "=")
		if !strings.HasPrefix(strings.ToUpper(name), "PG") {
			env = append(env, v)
		}
	}
	return append(env, "PGSERVICEFILE="+filepath.Join(dir, "pg-service"), "PGPASSFILE="+filepath.Join(dir, "pg-pass")), nil
}

type dumpCounter struct {
	w      io.Writer
	n      int64
	header [5]byte
}

func (w *dumpCounter) Write(p []byte) (int, error) {
	n, err := w.w.Write(p)
	if w.n < 5 {
		copy(w.header[w.n:], p[:n])
	}
	w.n += int64(n)
	return n, err
}

// stderr is discarded: libpq diagnostics may include credentials.
var dumpVersion = regexp.MustCompile(`^pg_dump \(PostgreSQL\) 18(?:\.|\s|$)`)

func stageDump(ctx context.Context, executable, rawURL, snapshot, dir string) (Part, error) {
	if executable == "" {
		executable = "pg_dump"
	}
	if err := ctx.Err(); err != nil {
		return Part{}, err
	}
	version, err := exec.CommandContext(ctx, executable, "--version").Output()
	if err != nil || len(version) > 1024 || !dumpVersion.Match(version) {
		return Part{}, ErrDump
	}
	env, err := connectionFiles(rawURL, dir)
	if err != nil {
		return Part{}, err
	}
	identity, err := age.GenerateX25519Identity()
	if err != nil {
		return Part{}, ErrDump
	}
	f, err := os.CreateTemp(dir, "dump-encrypted-*")
	if err != nil {
		return Part{}, ErrDump
	}
	name := f.Name()
	ok := false
	defer func() {
		f.Close()
		if !ok {
			os.Remove(name)
		}
	}()
	encrypted, err := age.Encrypt(f, identity.Recipient())
	if err != nil {
		return Part{}, ErrDump
	}
	count := &dumpCounter{w: &archiveBoundWriter{writer: encrypted, left: archiveMaxPlaintext}}
	cmd := exec.CommandContext(ctx, executable, "--format=custom", "--no-password", "--lock-wait-timeout=5000", "--snapshot="+snapshot, "--dbname=service=mimas_backup")
	cmd.Env = env
	cmd.Stdout = count
	cmd.Stderr = io.Discard
	if err := cmd.Run(); err != nil {
		if ctx.Err() != nil {
			return Part{}, ctx.Err()
		}
		return Part{}, ErrDump
	}
	if count.n < 5 || string(count.header[:]) != "PGDMP" {
		return Part{}, ErrDump
	}
	if err := encrypted.Close(); err != nil {
		return Part{}, ErrDump
	}
	if err := f.Sync(); err != nil {
		return Part{}, ErrDump
	}
	if err := f.Close(); err != nil {
		return Part{}, ErrDump
	}
	ok = true
	return Part{Name: DatabasePart, Size: count.n, Open: func() (io.ReadCloser, error) {
		file, err := os.Open(name)
		if err != nil {
			return nil, ErrDump
		}
		r, err := age.Decrypt(file, identity)
		if err != nil {
			file.Close()
			return nil, ErrDump
		}
		return &dumpReader{Reader: r, Closer: file}, nil
	}}, nil
}

type dumpReader struct {
	io.Reader
	io.Closer
}
