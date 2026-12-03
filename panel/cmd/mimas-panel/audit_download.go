package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"mime"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/1mishots/mimas/panel/internal/auth"
	"github.com/1mishots/mimas/panel/internal/page"
)

const auditExportRowLimit = 16 << 10 // audit details are capped at 8192 bytes in PostgreSQL

func runAuditDownload(ctx context.Context, args []string) error {
	flags := flag.NewFlagSet("mimas-panel export-audit", flag.ContinueOnError)
	origin := flags.String("url", "", "panel HTTPS origin")
	output := flags.String("out", "mimas-audit.ndjson", "new private NDJSON file")
	if err := flags.Parse(args); err != nil {
		return err
	}
	if flags.NArg() != 0 {
		return errors.New("export-audit takes -url and -out; provide the session on stdin")
	}
	info, err := os.Stdin.Stat()
	if err != nil || info.Mode()&os.ModeCharDevice != 0 {
		return errors.New("pipe the confirmed session token to export-audit on stdin")
	}
	if err := downloadAudit(ctx, *origin, *output, os.Stdin, nil); err != nil {
		return err
	}
	fmt.Printf("audit exported to %q\n", *output)
	return nil
}

func downloadAudit(ctx context.Context, rawOrigin, output string, input io.Reader, transport http.RoundTripper) error {
	u, err := url.Parse(rawOrigin)
	if err != nil || u.Scheme != "https" || u.Hostname() == "" || u.User != nil ||
		(u.Path != "" && u.Path != "/") || u.RawPath != "" || u.RawQuery != "" ||
		u.ForceQuery || strings.Contains(rawOrigin, "#") {
		return errors.New("export-audit needs -url with the panel's HTTPS origin")
	}
	u.Path = "/api/v1/audit/export"
	if output == "" {
		return errors.New("export-audit needs a new output file")
	}
	if _, err := os.Lstat(output); !errors.Is(err, os.ErrNotExist) {
		return errors.New("the audit output path exists or cannot be checked")
	}

	temp, err := os.CreateTemp(filepath.Dir(output), ".mimas-audit-*.tmp")
	if err != nil {
		return errors.New("cannot create the private audit output file")
	}
	defer os.Remove(temp.Name())
	defer temp.Close()
	info, err := temp.Stat()
	if err != nil || (runtime.GOOS != "windows" && info.Mode().Perm() != 0600) {
		return errors.New("the audit output directory must support files with mode 0600")
	}

	line, err := bufio.NewReaderSize(input, 128).ReadSlice('\n')
	defer clear(line)
	if err != nil && !errors.Is(err, io.EOF) {
		return errors.New("cannot read the session token")
	}
	token := string(bytes.TrimSuffix(bytes.TrimSuffix(line, []byte{'\n'}), []byte{'\r'}))
	if !auth.ValidSessionToken(token) {
		return errors.New("provide a confirmed administrator session token on stdin")
	}

	client := &http.Client{
		Transport: transport,
		Timeout:   time.Minute,
		CheckRedirect: func(*http.Request, []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}
	var after, ceiling int64
	query := url.Values{"limit": {strconv.Itoa(page.MaxLimit)}}
	for {
		query.Set("after", strconv.FormatInt(after, 10))
		u.RawQuery = query.Encode()
		through, next, err := downloadAuditPage(ctx, temp, client, u, token, after, ceiling, query.Has("through"))
		if err != nil {
			return err
		}
		if next == 0 {
			break
		}
		after, ceiling = next, through
		query.Set("through", strconv.FormatInt(ceiling, 10))
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	if err := temp.Sync(); err != nil {
		return errors.New("cannot sync the completed audit file")
	}
	if err := temp.Close(); err != nil {
		return errors.New("cannot close the completed audit file")
	}
	// The temporary file is in the destination directory. Linking publishes
	// the verified file exclusively, even if another export just finished.
	if err := os.Link(temp.Name(), output); err != nil {
		return errors.New("cannot publish the audit file; choose a new path on a filesystem that supports hard links")
	}
	return nil
}

func downloadAuditPage(ctx context.Context, dst io.Writer, client *http.Client, u *url.URL, token string, after, ceiling int64, continued bool) (int64, int64, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, u.String(), nil)
	if err != nil {
		return 0, 0, errors.New("cannot prepare the audit request")
	}
	req.Header.Set("Authorization", "Bearer "+token)
	req.Header.Set("Accept", "application/x-ndjson")
	resp, err := client.Do(req)
	if err != nil {
		if ctx.Err() != nil {
			return 0, 0, ctx.Err()
		}
		return 0, 0, errors.New("cannot reach the panel over trusted HTTPS")
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return 0, 0, fmt.Errorf("panel returned HTTP %d for the audit export", resp.StatusCode)
	}
	media, _, err := mime.ParseMediaType(resp.Header.Get("Content-Type"))
	if err != nil || media != "application/x-ndjson" {
		return 0, 0, errors.New("panel did not return NDJSON")
	}
	through, err := readAuditID(resp.Header.Values("X-Mimas-Audit-Through"), false)
	if err != nil || through < after || (continued && through != ceiling) {
		return 0, 0, errors.New("invalid or changed audit export ceiling")
	}
	next, err := readAuditID(resp.Header.Values("X-Mimas-Next-After"), true)
	if err != nil || (next != 0 && (next <= after || next >= through)) {
		return 0, 0, errors.New("invalid audit export cursor")
	}
	last, err := copyAuditRows(dst, resp.Body, after, through)
	if err != nil {
		return 0, 0, err
	}
	if next != 0 && next != last {
		return 0, 0, errors.New("audit export cursor disagrees with the downloaded records")
	}
	return through, next, nil
}

func readAuditID(values []string, optional bool) (int64, error) {
	if optional && len(values) == 0 {
		return 0, nil
	}
	if len(values) == 1 {
		id, err := strconv.ParseInt(values[0], 10, 64)
		if err == nil && id >= 0 && (!optional || id > 0) && values[0] == strconv.FormatInt(id, 10) {
			return id, nil
		}
	}
	return 0, errors.New("invalid audit export header")
}

func copyAuditRows(dst io.Writer, body io.Reader, after, through int64) (int64, error) {
	r := bufio.NewReaderSize(body, auditExportRowLimit)
	last := after
	for count := 0; ; count++ {
		row, err := r.ReadSlice('\n')
		if err == io.EOF && len(row) == 0 {
			return last, nil
		}
		var event struct {
			ID int64 `json:"id"`
		}
		if err != nil || count == page.MaxLimit || !utf8.Valid(row) ||
			json.Unmarshal(row, &event) != nil || event.ID <= last || event.ID > through {
			return 0, errors.New("audit page is incomplete or contains invalid or unordered NDJSON")
		}
		if _, err := dst.Write(row); err != nil {
			return 0, errors.New("cannot write the private audit output file")
		}
		last = event.ID
	}
}
