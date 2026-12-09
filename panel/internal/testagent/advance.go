package testagent

import (
	"errors"
	"fmt"

	"github.com/1mishots/mimas/panel/internal/epochadvance"
)

// ErrAdvanceRefused: the node did not take the EpochAdvance.
var ErrAdvanceRefused = errors.New("epoch advance refused by the node")

// AdoptAdvance checks a signed EpochAdvance as the node must (ADR-0024
// п. 4) and takes its epoch: the signature with the recovery key pinned at
// enrollment and its domain label, not_after on the node's own clock, the
// panel_id pinned at enrollment and from_epoch equal to the node's epoch.
// The format already requires to_epoch above from_epoch, so the epoch only
// rises. The panel only carries the file; the node trusts the signature.
//
// The real agent keeps the epoch on disk before it answers (R12); the test
// agent keeps it in memory.
func (a *Agent) AdoptAdvance(signed string) error {
	adv, err := epochadvance.Verify(a.recoveryKey, []byte(signed), a.clock())
	if err != nil {
		return fmt.Errorf("%w: %v", ErrAdvanceRefused, err)
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	switch {
	case adv.PanelID != a.panelID:
		return fmt.Errorf("%w: for another panel", ErrAdvanceRefused)
	case adv.FromEpoch != a.epoch:
		return fmt.Errorf("%w: from epoch %d, the node is at %d", ErrAdvanceRefused, adv.FromEpoch, a.epoch)
	}
	a.epoch = adv.ToEpoch
	return nil
}

// refusal is the panel's reply to a request at another epoch.
type refusal struct {
	Error        string `json:"error"`
	EpochAdvance string `json:"epoch_advance"`
}

// adoptFrom takes the EpochAdvance a refusal carries, if any; it reports
// whether the node took one.
func (a *Agent) adoptFrom(r refusal) (bool, error) {
	if r.Error != "epoch_behind" || r.EpochAdvance == "" {
		return false, nil
	}
	if err := a.AdoptAdvance(r.EpochAdvance); err != nil {
		return false, err
	}
	return true, nil
}
