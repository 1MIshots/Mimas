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
	state     string
	confirmed bool // the panel recorded the result
}

// commandJournal is the durable part of the node's command state.
type commandJournal struct {
	hwm  int64                 // every command up to it finished on this node
	done map[int64]doneCommand // finished above hwm, or not yet confirmed
	runs int                   // how many commands actually ran (a test counter)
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
	if !c.Deadline.After(now) {
		state = "failed" // expired: answered, never run
	} else {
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
// results; it returns the commands refused as replays.
func (a *Agent) PollCommands(ctx context.Context) ([]CommandMsg, error) {
	var out struct {
		Epoch    int64 `json:"control_epoch"`
		Commands []struct {
			ID       string    `json:"command_id"`
			Seq      int64     `json:"seq"`
			Deadline time.Time `json:"deadline"`
		} `json:"commands"`
	}
	status, err := a.post(ctx, "/v1/commands/poll", map[string]any{}, &out)
	if err != nil {
		return nil, err
	}
	if status != http.StatusOK {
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
	if len(acks) == 0 {
		return refused, nil
	}
	var res struct {
		Results []struct {
			CommandID string `json:"command_id"`
			Status    string `json:"status"`
		} `json:"results"`
	}
	if status, err := a.post(ctx, "/v1/commands/ack", map[string]any{"acks": acks}, &res); err != nil || status != http.StatusOK {
		return refused, fmt.Errorf("ack: %d %v", status, err)
	}
	for _, r := range res.Results {
		if r.Status == "recorded" {
			a.ConfirmCommand(r.CommandID)
		}
	}
	return refused, nil
}
