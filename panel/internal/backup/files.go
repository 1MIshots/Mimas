package backup

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"sort"
	"time"
)

var ErrFile = errors.New("backup file could not be safely published or retained")
var ErrDurability = errors.New("backup file exists, but directory sync failed; durability is unconfirmed; retain the reported file and checksum")

type archivePublication struct {
	sha256 string
	info   os.FileInfo
}

func publish(ctx context.Context, path string, write func(io.Writer) error) (archivePublication, error) {
	f, err := os.CreateTemp(filepath.Dir(path), ".mimas-backup-*")
	if err != nil {
		return archivePublication{}, ErrFile
	}
	defer os.Remove(f.Name())
	defer f.Close()
	h := sha256.New()
	if err := write(io.MultiWriter(f, h)); err != nil {
		return archivePublication{}, err
	}
	if err := ctx.Err(); err != nil {
		return archivePublication{}, err
	}
	if err := f.Sync(); err != nil {
		return archivePublication{}, ErrFile
	}
	info, err := f.Stat()
	if err != nil {
		return archivePublication{}, ErrFile
	}
	if err := f.Close(); err != nil {
		return archivePublication{}, ErrFile
	}
	// Hard-link publication refuses any existing destination, including links.
	if err := os.Link(f.Name(), path); err != nil {
		return archivePublication{}, ErrFile
	}
	published := archivePublication{sha256: hex.EncodeToString(h.Sum(nil)), info: info}
	if runtime.GOOS != "windows" {
		d, err := os.Open(filepath.Dir(path))
		if err != nil {
			return published, ErrDurability
		}
		err = d.Sync()
		d.Close()
		if err != nil {
			return published, ErrDurability
		}
	}
	return published, nil
}

// Prune retains all backups from at least days newest distinct UTC dates.
// Unknown names, links and directories are never candidates for removal.
func Prune(dir string, days int) (int, error) {
	if days < 7 || days > 3650 {
		return 0, ErrFile
	}
	entries, err := os.ReadDir(dir)
	if err != nil {
		return 0, ErrFile
	}
	type candidate struct{ name, day string }
	var files []candidate
	dates := map[string]bool{}
	for _, e := range entries {
		match := generationPattern.FindStringSubmatch(e.Name())
		if match == nil || !e.Type().IsRegular() {
			continue
		}
		if _, err := time.Parse("20060102T150405.000000000Z", match[1]); err != nil {
			continue
		}
		day := match[1][:8]
		dates[day] = true
		files = append(files, candidate{e.Name(), day})
	}
	ordered := make([]string, 0, len(dates))
	for day := range dates {
		ordered = append(ordered, day)
	}
	sort.Sort(sort.Reverse(sort.StringSlice(ordered)))
	if len(ordered) <= days {
		return 0, nil
	}
	floor := ordered[days-1]
	removed := 0
	for _, f := range files {
		if f.day >= floor {
			continue
		}
		if err := os.Remove(filepath.Join(dir, f.name)); err != nil {
			return removed, ErrFile
		}
		removed++
	}
	return removed, nil
}

var generationPattern = regexp.MustCompile(`^mimas-backup-v1-(\d{8}T\d{6}\.\d{9}Z)-[A-Z2-7]{26}\.age$`)

func generationName(now time.Time) string {
	return "mimas-backup-v1-" + now.UTC().Format("20060102T150405.000000000Z") + "-" + rand.Text()[:26] + ".age"
}
