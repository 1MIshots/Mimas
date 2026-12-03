package lease

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestParseUptime(t *testing.T) {
	for text, want := range map[string]time.Duration{
		"26206.37 301291.81\n": 26206*time.Second + 370*time.Millisecond,
		"0.00 0.00\n":          0,
		"12.05":                12*time.Second + 50*time.Millisecond,
	} {
		if got, err := ParseUptime(text); err != nil || got != want {
			t.Fatalf("ParseUptime(%q) = %v, %v; want %v", text, got, err, want)
		}
	}
	for _, text := range []string{"", "\n", "12", "12.3", "12.345", ".05", "-1.00", "+1.00", "1.-5", "x.00",
		"9223372037.00", "99999999999999999999.00"} {
		if got, err := ParseUptime(text); err == nil {
			t.Fatalf("ParseUptime(%q) = %v, want an error", text, got)
		}
	}
}

func TestParseBootID(t *testing.T) {
	if got, err := ParseBootID(bootA + "\n"); err != nil || got != bootA {
		t.Fatalf("ParseBootID = %q, %v", got, err)
	}
	for _, text := range []string{"", "\n", bootA, bootA + "\n\n", " " + bootA + "\n", "D2C7A936-8366-42F7-B47C-33DFC9D103E7\n",
		"11111111-1111-4111-8111-11111111111\n", "11111111-1111-4111-8111-1111111111111\n",
		"11111111111114111811111111111111111\n", "1111111g-1111-4111-8111-111111111111\n"} {
		if got, err := ParseBootID(text); err == nil {
			t.Fatalf("ParseBootID(%q) = %q, want an error", text, got)
		}
	}
}

type fakeProc struct {
	dir    string
	wall   time.Time
	synced bool
	err    error
	during func() // runs between the two boot id reads
}

func newProc(t *testing.T, uptime, boot string) *fakeProc {
	t.Helper()
	p := &fakeProc{dir: t.TempDir(), wall: time.Now(), synced: true}
	if err := os.MkdirAll(filepath.Join(p.dir, "sys", "kernel", "random"), 0o700); err != nil {
		t.Fatal(err)
	}
	p.set(t, uptime, boot)
	return p
}

func (p *fakeProc) set(t *testing.T, uptime, boot string) {
	t.Helper()
	if err := os.WriteFile(filepath.Join(p.dir, "uptime"), []byte(uptime), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(p.dir, "sys", "kernel", "random", "boot_id"), []byte(boot), 0o600); err != nil {
		t.Fatal(err)
	}
}

func (p *fakeProc) reader() Reader {
	return Reader{Proc: p.dir, Now: func() time.Time { return p.wall },
		Synced: func() (bool, error) {
			if p.during != nil {
				p.during()
			}
			return p.synced, p.err
		}}
}

func TestReaderReadsBothClocksWithoutMonotonicTime(t *testing.T) {
	p := newProc(t, "1000.25 1.00\n", bootA+"\n")
	c, err := p.reader().Read()
	if err != nil {
		t.Fatal(err)
	}
	if c.Boot != 1000*time.Second+250*time.Millisecond || c.BootID != bootA || !c.WallSynced || !c.Wall.Equal(p.wall) {
		t.Fatalf("clock %+v", c)
	}
	// Wall times are compared with stored ones; Go's monotonic reading would
	// silently replace the wall clock in comparisons within one process.
	if strings.Contains(c.Wall.String(), "m=") {
		t.Fatalf("wall time keeps a monotonic reading: %s", c.Wall)
	}
	p.synced = false
	if c, err := p.reader().Read(); err != nil || c.WallSynced {
		t.Fatalf("unsynchronized clock read as %+v, %v", c, err)
	}
}

func TestReaderRefusesWhatItCannotTrust(t *testing.T) {
	for name, change := range map[string]func(*testing.T, *fakeProc){
		"no uptime":        func(t *testing.T, p *fakeProc) { os.Remove(filepath.Join(p.dir, "uptime")) },
		"no boot id":       func(t *testing.T, p *fakeProc) { os.Remove(filepath.Join(p.dir, "sys", "kernel", "random", "boot_id")) },
		"bad uptime":       func(t *testing.T, p *fakeProc) { p.set(t, "1000.2 1.00\n", bootA+"\n") },
		"bad boot id":      func(t *testing.T, p *fakeProc) { p.set(t, "1000.25 1.00\n", "boot\n") },
		"sync unavailable": func(t *testing.T, p *fakeProc) { p.err = errors.New("adjtimex failed") },
		"boot changed during the read": func(t *testing.T, p *fakeProc) {
			p.during = func() { p.set(t, "1.00 1.00\n", bootB+"\n") }
		},
	} {
		t.Run(name, func(t *testing.T) {
			p := newProc(t, "1000.25 1.00\n", bootA+"\n")
			change(t, p)
			if c, err := p.reader().Read(); err == nil {
				t.Fatalf("read %+v, want an error", c)
			}
		})
	}
}

// The whole path through the kernel files: a lease taken on one boot and
// checked after the boot id and boot clock of /proc change.
func TestRebootThroughProcFiles(t *testing.T) {
	p := newProc(t, "5000.00 1.00\n", bootA+"\n")
	received := time.Date(2026, 12, 3, 12, 0, 0, 0, time.UTC)
	p.wall = received
	now, err := p.reader().Read()
	if err != nil {
		t.Fatal(err)
	}
	l, err := Accept(Grant{User: "alice", Version: 1, TTL: time.Hour, Expires: received.Add(time.Hour)}, 24*time.Hour, now)
	if err != nil {
		t.Fatal(err)
	}
	l = persisted(t, l)
	// Reboot: new boot id, boot clock restarts, 20 minutes really passed.
	p.set(t, "40.00 1.00\n", bootB+"\n")
	p.wall = received.Add(20 * time.Minute)
	for _, synced := range []bool{true, false} {
		p.synced = synced
		now, err := p.reader().Read()
		if err != nil {
			t.Fatal(err)
		}
		r, changed := l.Rebind(now)
		if synced {
			if !changed || r.NotAfterBoot != 40*time.Second+40*time.Minute {
				t.Fatalf("synchronized reboot: %+v %v", r, changed)
			}
			mustState(t, r, now, Valid, 40*time.Minute)
		} else {
			if changed {
				t.Fatalf("unsynchronized reboot rebound %+v", r)
			}
			mustState(t, l, now, Expired, 0)
		}
	}
}
