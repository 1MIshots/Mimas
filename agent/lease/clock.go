package lease

import (
	"errors"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

// Reader reads the node clocks. The zero value reads the running kernel;
// the fields replace its parts in tests.
type Reader struct {
	Proc   string               // procfs root; default "/proc"
	Now    func() time.Time     // wall clock; default time.Now
	Synced func() (bool, error) // wall-clock synchronization; default the kernel's
}

// ReadClock reads the clocks of the running kernel.
func ReadClock() (Clock, error) { return Reader{}.Read() }

// Read returns one consistent reading. Any doubt is an error, which the
// caller treats like an expired lease. The boot id is read before and after
// the other values so that all of them belong to one boot.
func (r Reader) Read() (Clock, error) {
	proc, now, synced := r.Proc, r.Now, r.Synced
	if proc == "" {
		proc = "/proc"
	}
	if now == nil {
		now = time.Now
	}
	if synced == nil {
		synced = kernelSynced
	}
	before, err := readBootID(proc)
	if err != nil {
		return Clock{}, err
	}
	data, err := os.ReadFile(filepath.Join(proc, "uptime"))
	if err != nil {
		return Clock{}, err
	}
	boot, err := ParseUptime(string(data))
	if err != nil {
		return Clock{}, err
	}
	// Round(0) drops Go's monotonic reading: within one process it would
	// silently replace the wall clock in comparisons with this value.
	wall := now().Round(0)
	ok, err := synced()
	if err != nil {
		return Clock{}, fmt.Errorf("lease: wall-clock synchronization unknown: %w", err)
	}
	after, err := readBootID(proc)
	if err != nil {
		return Clock{}, err
	}
	if after != before {
		return Clock{}, errors.New("lease: boot id changed during the clock reading")
	}
	return Clock{Wall: wall, Boot: boot, BootID: before, WallSynced: ok}, nil
}

func readBootID(proc string) (string, error) {
	data, err := os.ReadFile(filepath.Join(proc, "sys", "kernel", "random", "boot_id"))
	if err != nil {
		return "", err
	}
	return ParseBootID(string(data))
}

// ParseUptime reads the first field of /proc/uptime ("seconds.hundredths"):
// CLOCK_BOOTTIME, which includes suspend and cannot be set.
func ParseUptime(text string) (time.Duration, error) {
	fields := strings.Fields(text)
	if len(fields) == 0 {
		return 0, errors.New("lease: empty uptime")
	}
	whole, fraction, ok := strings.Cut(fields[0], ".")
	if !ok || len(fraction) != 2 || whole == "" {
		return 0, errors.New("lease: uptime must be seconds with two decimals")
	}
	seconds, err := strconv.ParseUint(whole, 10, 63)
	if err != nil {
		return 0, fmt.Errorf("lease: uptime: %w", err)
	}
	hundredths, err := strconv.ParseUint(fraction, 10, 8)
	if err != nil {
		return 0, fmt.Errorf("lease: uptime: %w", err)
	}
	if seconds > uint64(math.MaxInt64/int64(time.Second))-1 {
		return 0, errors.New("lease: uptime out of range")
	}
	return time.Duration(seconds)*time.Second + time.Duration(hundredths)*10*time.Millisecond, nil
}

// ParseBootID reads /proc/sys/kernel/random/boot_id: one lowercase UUID and
// a newline.
func ParseBootID(text string) (string, error) {
	id, ok := strings.CutSuffix(text, "\n")
	if !ok || len(id) != 36 {
		return "", errors.New("lease: malformed boot id")
	}
	for i, c := range id {
		switch i {
		case 8, 13, 18, 23:
			if c != '-' {
				return "", errors.New("lease: malformed boot id")
			}
		default:
			if (c < '0' || c > '9') && (c < 'a' || c > 'f') {
				return "", errors.New("lease: malformed boot id")
			}
		}
	}
	return id, nil
}
