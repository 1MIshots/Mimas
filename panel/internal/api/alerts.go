package api

import (
	"errors"
	"net/http"
	"time"

	"github.com/jackc/pgx/v5"

	"github.com/1mishots/mimas/panel/internal/alerts"
	"github.com/1mishots/mimas/panel/internal/page"
	"github.com/1mishots/mimas/panel/internal/recovery"
)

var errNoRecoveryKey = errors.New("no recovery public key is configured")

func (h *handler) finishRecovery(w http.ResponseWriter, r *http.Request) {
	var in struct {
		RestoreID string `json:"restore_id"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "finish recovery", err)
		return
	}
	if err := recovery.Finish(r.Context(), h.pool, in.RestoreID); err != nil {
		h.fail(w, "finish recovery", err)
		return
	}
	reply(w, http.StatusOK, map[string]any{"finished": true, "restore_id": in.RestoreID})
}

// advanceEpoch takes the signed EpochAdvance an Administrator uploads, as
// the text of the file mimas-recovery wrote (ADR-0024 п. 4, A2 step 9г).
// The recovery package checks it and moves the panel to phase 2; a refusal
// says why. The route needs a fresh confirmation (routes.go).
func (h *handler) advanceEpoch(w http.ResponseWriter, r *http.Request) {
	var in struct {
		EpochAdvance string `json:"epoch_advance"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "epoch advance", err)
		return
	}
	if h.recoveryKey == nil {
		h.fail(w, "epoch advance", errNoRecoveryKey)
		return
	}
	a, err := recovery.AdvanceEpoch(r.Context(), h.pool, h.recoveryKey, h.nodes.CAFingerprint(), []byte(in.EpochAdvance), time.Now())
	if err != nil {
		h.fail(w, "epoch advance", err)
		return
	}
	mark, err := recovery.Current(r.Context(), h.pool)
	if err != nil {
		h.fail(w, "epoch advance", err)
		return
	}
	if mark != nil {
		mark.BackupCreatedAt, mark.StartedAt = mark.BackupCreatedAt.UTC(), mark.StartedAt.UTC()
	}
	h.logger.Info("epoch advanced", "from_epoch", a.FromEpoch, "to_epoch", a.ToEpoch, "restore_id", a.RestoreID, "by", principal(r).Username)
	reply(w, http.StatusOK, map[string]any{"recovery_mode": mark, "control_epoch": a.ToEpoch})
}

// declareUnreachable lets an Administrator declare a node that stays
// silent after a restore unreachable, with a reason (ADR-0024 п. 7, A2 step
// 9ж). The route needs a fresh confirmation (routes.go); the recovery
// package refuses it outside phase 2.
func (h *handler) declareUnreachable(w http.ResponseWriter, r *http.Request) {
	var in struct {
		Reason string `json:"reason"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "declare a node unreachable", err)
		return
	}
	d, err := recovery.DeclareUnreachable(r.Context(), h.pool, r.PathValue("id"), principal(r).AdminID, in.Reason)
	if err != nil {
		h.fail(w, "declare a node unreachable", err)
		return
	}
	if !d.Already {
		h.logger.Info("node declared unreachable", "node_id", d.NodeID, "restore_id", d.RestoreID, "by", principal(r).Username)
	}
	reply(w, http.StatusOK, struct {
		Declared bool `json:"declared"`
		recovery.Declaration
	}{true, d})
}

// recoveryMode tells every role's session whether the panel is in recovery
// mode after a restore (ADR-0024 п. 3), so the web interface shows it on
// every page: the mark, or null, and the evidence of the nodes (step 9в).
func (h *handler) recoveryMode(w http.ResponseWriter, r *http.Request) {
	// The mark and the evidence come from one snapshot (A2 step 9в): the
	// evidence shown always belongs to the restore shown.
	var mark *recovery.Mark
	var evidence *recovery.Report
	err := pgx.BeginTxFunc(r.Context(), h.pool, pgx.TxOptions{IsoLevel: pgx.RepeatableRead, AccessMode: pgx.ReadOnly}, func(tx pgx.Tx) error {
		var err error
		if mark, err = recovery.Current(r.Context(), tx); err != nil {
			return err
		}
		evidence, err = recovery.EvidenceReport(r.Context(), tx)
		if err == nil && evidence != nil {
			evidence.Checks, err = recovery.Progress(r.Context(), tx, mark.RestoreID)
		}
		return err
	})
	if err != nil {
		h.fail(w, "recovery mode", err)
		return
	}
	if mark != nil {
		mark.BackupCreatedAt, mark.StartedAt = mark.BackupCreatedAt.UTC(), mark.StartedAt.UTC()
	}
	reply(w, http.StatusOK, map[string]any{"recovery_mode": mark, "evidence": evidence})
}

// listAlerts returns a page of the "needs attention" catalog (ТЗ §10.1;
// ADR-0026 п. 9) to every role's session: the open alerts by default, or
// those in ?state=acknowledged|resolved, in the order they first appeared.
func (h *handler) listAlerts(w http.ResponseWriter, r *http.Request) {
	pg, err := page.Parse(r.URL.Query())
	if err != nil {
		h.fail(w, "alerts", err)
		return
	}
	state := alerts.State(r.URL.Query().Get("state"))
	if state == "" {
		state = alerts.StateOpen
	}
	list, err := alerts.New(h.pool).List(r.Context(), state, pg.After, pg.Limit)
	if err != nil {
		h.fail(w, "alerts", err)
		return
	}
	if list == nil {
		list = []alerts.Entry{}
	}
	last := ""
	if len(list) > 0 {
		last = list[len(list)-1].ID
	}
	reply(w, http.StatusOK, map[string]any{"alerts": list, "next_after": page.Next(len(list), pg.Limit, last)})
}

// acknowledgeAlert marks an open alert as seen by the calling Administrator.
// The body names how many occurrences were seen: if the alert occurred
// again meanwhile, the answer is 409 alert_changed and it stays open.
func (h *handler) acknowledgeAlert(w http.ResponseWriter, r *http.Request) {
	var in struct {
		Occurrences int64 `json:"occurrences"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "acknowledge alert", err)
		return
	}
	p := principal(r)
	id := r.PathValue("id")
	if err := alerts.New(h.pool).Acknowledge(r.Context(), p.AdminID, id, in.Occurrences); err != nil {
		h.fail(w, "acknowledge alert", err)
		return
	}
	h.logger.Info("alert acknowledged", "alert_id", id, "by", p.Username)
	w.WriteHeader(http.StatusNoContent)
}
