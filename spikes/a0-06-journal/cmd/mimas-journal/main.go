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
		fail(errors.New("usage: mimas-journal init|start|authorize|begin-revoke|collect|finalize|deliver|show [flags]"))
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
	_ = flags.Parse(os.Args[2:])
	store := journal.FileStore{Path: *statePath}
	if command == "init" {
		check(journal.Init(store, *node))
		emit(map[string]any{"ok": true})
		return
	}
	j, err := journal.Open(store)
	check(err)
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
			"last_seen": j.LastSeen(), "pending": j.Pending(), "revoking": j.Revoking(), "authorized": j.Authorized()}
		if *panelPath != "" {
			panel, err := journal.LoadPanel(*panelPath)
			if err == nil {
				out["panel_records"], out["panel_totals"], out["panel_uncertain"] = panel.Records(j.Node()), panel.Totals, panel.Uncertain
			} else if !errors.Is(err, journal.ErrNoState) {
				fail(err)
			}
		}
		emit(out)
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
