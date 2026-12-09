package testagent

import (
	"context"
	"errors"
	"fmt"
	"maps"
	"net/http"
	"slices"
	"time"
)

// The node side of commands (ADR-0021 У3, MIM-NODE-002): a command runs at
// most once, also after the node's journal of command ids was cleaned and
// the node restarted. The durable checks do not depend on that journal:
//
//   - the control epoch must equal the node's (ADR-0014);
//   - the sequence number must be above the high-water mark, below which
//     every command finished on this node, and not finished already;
//   - the deadline must not have passed (an expired command is answered
//     failed/expired and never run).
//
// A command that finished but whose result the panel has not recorded yet
// is answered again with the same result (a lost acknowledgement), not run
// again. Results are forgotten only after the panel recorded them.
//
// ADR-0021 Н1, Н2: the panel's floor (every number below it is finished on
// the panel and never sent again) raises the high-water mark over a number
// the panel expired before delivery, so the mark does not stop at it and
// the journal stays small. A command the panel marked needs_check is
// reconciled only from this journal: a result recorded here is sent with
// the basis "journal"; a command the journal does not know, or whose
// outcome it does not know (a crash between accepting and finishing), is
// left as it is.

var (
	// ErrReplay: an old command (at or below the high-water mark, or a
	// number reused with another id) is refused and not run.
	ErrReplay = errors.New("an old or repeated command is refused")
)

// CommandMsg is a command as the node receives it.
type CommandMsg struct {
	ID       string
	Seq      int64
	Epoch    int64
	Deadline time.Time
}

type doneCommand struct {
	id        string
	state     string // applied, failed, or needs_check when the outcome is unknown
	confirmed bool   // the panel recorded the result, or holds a final outcome
}

// CommandRef names a command the panel lists as waiting for a check.
type CommandRef struct {
	ID  string `json:"command_id"`
	Seq int64  `json:"seq"`
}

// commandJournal is the durable part of the node's command state.
type commandJournal struct {
	hwm  int64                 // every command up to it finished on this node
	done map[int64]doneCommand // finished above hwm, or not yet confirmed
	runs int                   // how many commands actually ran (a test counter)
	// crashNext: the next command crashes between accepting and finishing
	// (a test switch); its outcome is unknown to the journal.
	crashNext bool
}

// ApplyCommand runs a command at most once and returns its final state;
// replay reports an answer repeated for a finished command.
func (a *Agent) ApplyCommand(c CommandMsg) (state string, replay bool, err error) {
	if err := a.checkEpoch(c.Epoch); err != nil {
		return "", false, err
	}
	now := a.clock()
	a.mu.Lock()
	defer a.mu.Unlock()
	j := &a.commands
	if j.done == nil {
		j.done = map[int64]doneCommand{}
	}
	if d, ok := j.done[c.Seq]; ok {
		if d.id != c.ID {
			return "", false, fmt.Errorf("%w: seq %d belongs to another command", ErrReplay, c.Seq)
		}
		return d.state, true, nil // the same command again: the same answer, not a second run
	}
	if c.Seq <= j.hwm {
		return "", false, fmt.Errorf("%w: seq %d is at or below the high-water mark %d", ErrReplay, c.Seq, j.hwm)
	}
	state = "applied"
	switch {
	case !c.Deadline.After(now):
		state = "failed" // expired: answered, never run
	case j.crashNext:
		state = "needs_check" // it may have run: never run again, never guessed
		j.crashNext = false
		j.runs++
	default:
		j.runs++
	}
	j.done[c.Seq] = doneCommand{id: c.ID, state: state}
	for {
		if _, ok := j.done[j.hwm+1]; !ok {
			break
		}
		j.hwm++
	}
	return state, false, nil
}

// CrashNextCommand makes the next command crash between accepting and
// finishing: the journal keeps it as run with an unknown outcome.
func (a *Agent) CrashNextCommand() {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.commands.crashNext = true
}

// AdvanceFloor takes the panel's floor at the node's control epoch: the
// high-water mark rises to floor-1 (never falls), and a result below the
// floor that the panel does not list as waiting for a check needs nothing
// more from the node.
func (a *Agent) AdvanceFloor(epoch, floor int64, needsCheck []CommandRef) error {
	if err := a.checkEpoch(epoch); err != nil {
		return err
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	j := &a.commands
	if floor-1 > j.hwm {
		j.hwm = floor - 1
	}
	// Results recorded just above the floor follow: the mark passes them.
	for {
		if _, ok := j.done[j.hwm+1]; !ok {
			break
		}
		j.hwm++
	}
	waiting := map[string]bool{}
	for _, c := range needsCheck {
		waiting[c.ID] = true
	}
	for seq, d := range j.done {
		if seq < floor && !d.confirmed && !waiting[d.id] {
			d.confirmed = true
			j.done[seq] = d
		}
	}
	return nil
}

// Reconcilable returns the results this journal can give for commands the
// panel lists as waiting for a check: only those it recorded with a known
// outcome.
func (a *Agent) Reconcilable(needsCheck []CommandRef) []map[string]any {
	a.mu.Lock()
	defer a.mu.Unlock()
	var out []map[string]any
	for _, c := range needsCheck {
		d, ok := a.commands.done[c.Seq]
		if !ok || d.id != c.ID || (d.state != "applied" && d.state != "failed") {
			continue
		}
		out = append(out, map[string]any{"command_id": c.ID, "seq": c.Seq, "state": d.state, "basis": "journal"})
	}
	return out
}

// CommandJournal returns the high-water mark and how many results the
// journal holds.
func (a *Agent) CommandJournal() (hwm int64, entries int) {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.commands.hwm, len(a.commands.done)
}

// ConfirmCommand marks a result recorded by the panel.
func (a *Agent) ConfirmCommand(id string) {
	a.mu.Lock()
	defer a.mu.Unlock()
	for seq, d := range a.commands.done {
		if d.id == id {
			d.confirmed = true
			a.commands.done[seq] = d
		}
	}
}

// PurgeCommandJournal forgets the results the panel recorded at or below the
// high-water mark: the journal of command ids is cleaned.
func (a *Agent) PurgeCommandJournal() int {
	a.mu.Lock()
	defer a.mu.Unlock()
	n := 0
	for _, seq := range slices.Collect(maps.Keys(a.commands.done)) {
		if d := a.commands.done[seq]; d.confirmed && seq <= a.commands.hwm {
			delete(a.commands.done, seq)
			n++
		}
	}
	return n
}

// Restart simulates a restart of the node process: what is durable stays
// (journals, epoch, high-water mark), what lives only in memory goes.
func (a *Agent) Restart() {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.loseAck = false
	a.modes = nil
}

// CommandRuns returns how many commands actually ran.
func (a *Agent) CommandRuns() int {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.commands.runs
}

// PollCommands takes commands by polling, applies each and acknowledges the
// results, takes the panel's floor and reconciles the commands waiting for a
// check from its journal; it returns the commands refused as replays.
func (a *Agent) PollCommands(ctx context.Context) ([]CommandMsg, error) {
	var out struct {
		Epoch    int64 `json:"control_epoch"`
		Commands []struct {
			ID       string    `json:"command_id"`
			Seq      int64     `json:"seq"`
			Deadline time.Time `json:"deadline"`
		} `json:"commands"`
		Floor      int64        `json:"floor"`
		NeedsCheck []CommandRef `json:"needs_check"`
		refusal
	}
	status, err := a.post(ctx, "/v1/commands/poll", map[string]any{}, &out)
	if err != nil {
		return nil, err
	}
	if status != http.StatusOK {
		// At an old epoch the refusal may carry the restored panel's
		// EpochAdvance (A2 step 9д): taken, the node says hello at the new
		// epoch; the next poll gets commands again.
		if took, err := a.adoptFrom(out.refusal); err != nil || took {
			if err == nil {
				err = a.Hello(ctx)
			}
			return nil, err
		}
		return nil, fmt.Errorf("poll: %d", status)
	}
	var acks []map[string]any
	var refused []CommandMsg
	for _, c := range out.Commands {
		msg := CommandMsg{ID: c.ID, Seq: c.Seq, Epoch: out.Epoch, Deadline: c.Deadline}
		state, _, err := a.ApplyCommand(msg)
		if err != nil {
			refused = append(refused, msg)
			continue
		}
		acks = append(acks, map[string]any{"command_id": c.ID, "seq": c.Seq, "state": state})
	}
	if err := a.report(ctx, "/v1/commands/ack", "acks", acks); err != nil {
		return refused, err
	}
	if err := a.AdvanceFloor(out.Epoch, out.Floor, out.NeedsCheck); err != nil {
		return refused, err
	}
	return refused, a.report(ctx, "/v1/commands/reconcile", "results", a.Reconcilable(out.NeedsCheck))
}

// report sends results (acknowledgements or reconciliations) and marks the
// ones the panel recorded.
func (a *Agent) report(ctx context.Context, path, field string, results []map[string]any) error {
	if len(results) == 0 {
		return nil
	}
	var res struct {
		Results []struct {
			CommandID string `json:"command_id"`
			Status    string `json:"status"`
		} `json:"results"`
	}
	if status, err := a.post(ctx, path, map[string]any{field: results}, &res); err != nil || status != http.StatusOK {
		return fmt.Errorf("%s: %d %v", path, status, err)
	}
	for _, r := range res.Results {
		if r.Status == "recorded" {
			a.ConfirmCommand(r.CommandID)
		}
	}
	return nil
}
