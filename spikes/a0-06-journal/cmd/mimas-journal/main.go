// Command mimas-journal runs one Agent journal operation per process so a
// test can SIGKILL the Agent at any point. Experimental A0 tool only; it reads
// a disposable loopback Xray API and never changes the host network.
package main

import (
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"os"
	"os/exec"
	"strconv"
	"strings"
	"time"

	journal "github.com/1mishots/mimas/spikes/a0-06-journal"
)

func main() {
	if len(os.Args) < 2 {
		fail(errors.New("usage: mimas-journal init|start|authorize|begin-revoke|collect|finalize|deliver|show|lease-install|authorize-leased|enforce|servable [flags]"))
	}
	command := os.Args[1]
	flags := flag.NewFlagSet(command, flag.ExitOnError)
	statePath := flags.String("state", "", "journal state file")
	panelPath := flags.String("panel", "", "panel ledger file")
	node := flags.String("node", "", "node identity (init)")
	instance := flags.String("instance", "", "engine instance id issued by the Agent")
	users := flags.String("users", "", "comma-separated users the new instance serves")
	user := flags.String("user", "", "user (authorize, begin-revoke, finalize)")
	xray := flags.String("xray", "", "xray binary used for the API call")
	api := flags.String("api", "", "loopback Xray API address")
	dropAck := flags.Bool("drop-ack", false, "store at the panel but lose the ACK")
	version := flags.Uint64("version", 0, "entitlement version of the lease")
	ttlMS := flags.Int64("ttl-ms", 0, "lease TTL in milliseconds")
	expiresMS := flags.Int64("expires-unix-ms", 0, "panel wall-clock deadline (Unix ms)")
	tag := flags.String("tag", "", "inbound tag for rmu (enforce)")
	_ = flags.Parse(os.Args[2:])
	store := journal.FileStore{Path: *statePath}
	if command == "init" {
		check(journal.Init(store, *node))
		emit(map[string]any{"ok": true})
		return
	}
	j, err := journal.Open(store)
	check(err)
	// ADR-0010: keep the engine lease file in step with every change of
	// leases or authorization, so the engine enforces them without us.
	switch command {
	case "start", "authorize", "begin-revoke", "finalize", "lease-install", "authorize-leased", "enforce", "lease-sync":
		defer syncEngineLeases(j)
	}
	switch command {
	case "start":
		var list []string
		if *users != "" {
			list = strings.Split(*users, ",")
		}
		lost, err := j.StartInstance(*instance, list)
		check(err)
		pauseAfterDurableWrite()
		emit(map[string]any{"lost": lost})
	case "authorize":
		check(j.Authorize(*user))
		emit(map[string]any{"ok": true})
	case "begin-revoke":
		check(j.BeginRevoke(*user))
		emit(map[string]any{"ok": true})
	case "collect":
		reading := read(*xray, *api, *instance)
		batches, err := j.Collect(reading)
		check(err)
		pauseAfterDurableWrite()
		emit(map[string]any{"batches": batches})
	case "finalize":
		reading := read(*xray, *api, *instance)
		batch, err := j.Finalize(*user, reading)
		check(err)
		pauseAfterDurableWrite()
		emit(map[string]any{"final": batch})
	case "deliver":
		panel, err := journal.LoadPanel(*panelPath)
		if errors.Is(err, journal.ErrNoState) {
			panel, err = journal.NewPanel(), nil
		}
		check(err)
		ack, err := panel.Ingest(j.Pending())
		check(err)
		check(journal.SavePanel(*panelPath, panel)) // durable before ACK
		pauseAfterDurableWrite()                    // crash here: stored at the panel, ACK lost
		if !*dropAck && ack > 0 {
			check(j.Ack(ack))
			pauseAfterDurableWrite()
		}
		emit(map[string]any{"ack": ack, "ack_dropped": *dropAck})
	case "show":
		out := map[string]any{"instance": j.Instance(), "epoch": j.Epoch(), "next_seq": j.NextSeq(),
			"last_seen": j.LastSeen(), "pending": j.Pending(), "revoking": j.Revoking(), "authorized": j.Authorized(),
			"events": j.Events(), "events_truncated": j.EventsTruncated()}
		if *panelPath != "" {
			panel, err := journal.LoadPanel(*panelPath)
			if err == nil {
				out["panel_records"], out["panel_totals"], out["panel_uncertain"] = panel.Records(j.Node()), panel.Totals, panel.Uncertain
			} else if !errors.Is(err, journal.ErrNoState) {
				fail(err)
			}
		}
		emit(out)
	case "lease-install":
		now := nodeClock()
		lease, err := journal.NewLease(*user, *version, time.Duration(*ttlMS)*time.Millisecond,
			time.UnixMilli(*expiresMS), now)
		check(err)
		check(j.InstallLease(lease))
		pauseAfterDurableWrite()
		emit(map[string]any{"lease": lease, "status": lease.Status(now)})
	case "authorize-leased":
		check(j.AuthorizeLeased(*user, nodeClock()))
		emit(map[string]any{"ok": true})
	case "servable":
		emit(map[string]any{"users": j.ServableUsers(nodeClock())})
	case "enforce":
		emit(enforce(j, *xray, *api, *tag, *instance))
	case "lease-sync":
		emit(map[string]any{"ok": true})
	default:
		fail(fmt.Errorf("unknown command %q", command))
	}
}

// pauseAfterDurableWrite widens the window between a durable write and the
// reply/next step, so a crash test can kill the process inside it. Test only.
func pauseAfterDurableWrite() {
	if ms, err := strconv.Atoi(os.Getenv("MIMAS_JOURNAL_TEST_PAUSE_MS")); err == nil && ms > 0 && ms <= 1000 {
		time.Sleep(time.Duration(ms) * time.Millisecond)
	}
}

// enforce resumes unfinished revokes, then revokes every user whose lease is
// expired: durable event + intent, rmu, final reading. Strict mode: nothing
// is extended here, only the panel installs leases.
func enforce(j *journal.Journal, xray, api, tag, instance string) map[string]any {
	if tag == "" {
		fail(errors.New("enforce requires -tag"))
	}
	now := nodeClock()
	started := []string{}
	for _, u := range j.ExpiredUsers(now) {
		check(j.BeginRevokeExpired(u, now))
		pauseAfterDurableWrite() // crash here: intent durable, rmu not sent
		started = append(started, u)
	}
	syncEngineLeases(j) // expired users leave the engine file before rmu
	finalized := []string{}
	for _, u := range j.Revoking() {
		removeUser(xray, api, tag, u)
		_, err := j.Finalize(u, read(xray, api, instance))
		check(err)
		pauseAfterDurableWrite()
		finalized = append(finalized, u)
	}
	return map[string]any{"expired": started, "finalized": finalized, "boot": now.Boot, "boot_id_changed": os.Getenv("MIMAS_JOURNAL_TEST_BOOT_ID") != ""}
}

// syncEngineLeases writes the engine lease file atomically when
// MIMAS_JOURNAL_LEASE_FILE names one; otherwise it does nothing.
func syncEngineLeases(j *journal.Journal) {
	path := os.Getenv("MIMAS_JOURNAL_LEASE_FILE")
	if path == "" {
		return
	}
	data, err := j.SyncEngineLeases(nodeClock())
	check(err)
	check(journal.FileStore{Path: path}.Save(data))
}

// removeUser runs rmu; a user already removed by an interrupted earlier
// attempt is not an error (the patched build closed its flows then).
func removeUser(xray, api, tag, user string) {
	command := exec.Command(xray, "api", "rmu", "--server="+api, "-timeout=5", "-tag="+tag, user)
	command.WaitDelay = 2 * time.Second
	output, err := command.CombinedOutput()
	if err != nil && !strings.Contains(strings.ToLower(string(output)), "not found") {
		fail(fmt.Errorf("rmu %s: %v: %s", user, err, strings.TrimSpace(string(output))))
	}
}

// nodeClock reads the wall clock, the boot clock (/proc/uptime), the boot id
// and NTP synchronization. Test-only environment overrides change only this
// process's view; the host clock is never modified.
func nodeClock() journal.Clock {
	uptime, err := os.ReadFile("/proc/uptime")
	check(err)
	boot, err := journal.ParseUptime(string(uptime))
	check(err)
	id, err := os.ReadFile("/proc/sys/kernel/random/boot_id")
	check(err)
	synced, err := exec.Command("timedatectl", "show", "-p", "NTPSynchronized", "--value").Output()
	now := journal.Clock{Wall: time.Now(), Boot: boot, BootID: strings.TrimSpace(string(id)),
		WallSynced: err == nil && strings.TrimSpace(string(synced)) == "yes"}
	if offset, err := strconv.ParseInt(os.Getenv("MIMAS_JOURNAL_TEST_WALL_OFFSET_MS"), 10, 64); err == nil {
		now.Wall = now.Wall.Add(time.Duration(offset) * time.Millisecond)
	}
	if fake := os.Getenv("MIMAS_JOURNAL_TEST_BOOT_ID"); fake != "" {
		now.BootID = fake
	}
	if os.Getenv("MIMAS_JOURNAL_TEST_WALL_UNSYNCED") == "1" {
		now.WallSynced = false
	}
	return now
}

// read queries cumulative counters read-only: never with -reset.
func read(xray, api, instance string) journal.Reading {
	if xray == "" || api == "" || !strings.HasPrefix(api, "127.0.0.1:") {
		fail(errors.New("collect requires -xray and a loopback -api"))
	}
	command := exec.Command(xray, "api", "statsquery", "--server="+api, "-timeout=5", "-pattern=user>>>")
	command.WaitDelay = 2 * time.Second
	data, err := command.Output()
	check(err)
	users, err := journal.ParseXrayStats(data)
	check(err)
	return journal.Reading{Instance: instance, Users: users}
}

func emit(v any) {
	check(json.NewEncoder(os.Stdout).Encode(v))
}

func check(err error) {
	if err != nil {
		fail(err)
	}
}

func fail(err error) {
	fmt.Fprintln(os.Stderr, "mimas-journal:", err)
	os.Exit(1)
}
