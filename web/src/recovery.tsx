// The recovery mode banner (ADR-0024 п. 3): after a restore from a backup
// the panel hands nothing out to the nodes until the reconciliation. Every
// page says so, with the copy it came from and the next step. A failed
// check is shown as a failure, never taken for "not in recovery mode".
import { useState, type FormEvent } from "react";
import { api, type EvidenceReport, type PendingRight, type RecoveryMark, type Role } from "./api";
import { useConfirmed } from "./confirm";
import { FinishRecovery } from "./finishRecovery";
import { useLang, useT } from "./i18n";
import { UnreachableNode } from "./unreachable";
import { can, ErrorNote, Field, formatTime, LoadedView, More, Notice, UiError, useLoad, usePaged } from "./ui";

/** The largest signed EpochAdvance (epochadvance.MaxSize). */
const MAX_ADVANCE_BYTES = 4096;

/** The banner names at most this many silent nodes. */
const SILENT_SHOWN = 10;

/** Rights on one page of the reconciliation list. */
const RIGHTS_PAGE = 100;

/** The longest reason of a hand confirmation (entitlements.maxHandReason). */
const MAX_REASON = 500;

// The banner and the open card must agree on the restore and its phase,
// including when an EpochAdvance is uploaded while the card is open.
export function useRecovery(nodeId: string | null) {
  type Result = "finished" | "changed" | null;
  const [request, setRequest] = useState({ revision: 0, result: null as Result });
  const [dismissed, setDismissed] = useState(0);
  const { state } = useLoad(async () => ({ ...await api.recoveryMode(), request }), [nodeId, request]);
  const refresh = (result: Result = null) => setRequest((prev) => ({ revision: prev.revision + 1, result }));
  // Only announce a result once its follow-up GET has completed.
  const outcome = state.kind === "ready" && state.data.request.revision > dismissed ? state.data.request.result : null;
  return { state, reload: () => refresh(), refresh, alertRevision: request.revision, outcome,
    dismiss: () => setDismissed(request.revision) };
}
export type Recovery = ReturnType<typeof useRecovery>;

export function RecoveryBanner({ role, recovery }: { role: Role; recovery: Recovery }) {
  const t = useT();
  const lang = useLang();
  const { state, reload } = recovery;
  if (state.kind === "failed") {
    return (
      <div className="note note-error" role="alert">
        <p>{t("recovery.failed")}</p>
        <button type="button" onClick={reload}>{t("data.refresh")}</button>
      </div>
    );
  }
  if (state.kind !== "ready") return null;
  const { outcome, dismiss } = recovery;
  const message = outcome && (
    <Notice>
      {t(outcome === "finished" && state.data.recovery_mode === null && state.data.evidence === null
        ? "finish.done" : "finish.changed")}{" "}
      <button type="button" className="link" onClick={dismiss}>{t("finish.dismiss")}</button>
    </Notice>
  );
  if (state.data.recovery_mode === null) return message;
  const mark = state.data.recovery_mode;
  const evidence = state.data.evidence;
  return (
    <section aria-label={t("recovery.title")} className="note note-warn recovery" key={mark.restore_id}>
      {message}
      <p>{t("recovery.title")}</p>
      <p>{t("recovery.restored", { time: formatTime(lang, mark.backup_created_at) })}</p>
      <p>{t(mark.phase === 2 ? "recovery.phase2" : "recovery.phase1")}</p>
      {evidence && <Collected report={evidence} phase={mark.phase} />}
      <p>{t("recovery.next")}</p>
      {evidence && mark.phase === 1 && can.advanceEpoch(role) && <UploadAdvance mark={mark} report={evidence} onAccepted={reload} />}
      <RightsToggle role={role} />
      <FinishRecovery key={state.data.request.revision} mode={state.data} role={role} refresh={recovery.refresh} />
      <p className="muted">{t("recovery.id", { id: mark.restore_id })}</p>
      <p className="muted">{t("recovery.sha256", { sha: mark.backup_sha256 })}</p>
    </section>
  );
}

// Collected: how many nodes reported, the highest known epoch (the new one
// must exceed it, ADR-0024 п. 4) and which listed nodes are silent.
function Collected({ report, phase }: { report: EvidenceReport; phase: 1 | 2 }) {
  const t = useT();
  const silent = report.nodes.filter((n) => n.evidence === null).map((n) => n.name);
  const names = silent.slice(0, SILENT_SHOWN).join(", ");
  return (
    <>
      <p>{t("recovery.reported", { reported: report.nodes_reported, total: report.nodes_total })}</p>
      <p>
        {phase === 2
          ? t("recovery.newEpoch", { epoch: report.panel_epoch })
          : t("recovery.maxEpoch", { max: report.max_epoch, panel: report.panel_epoch })}
      </p>
      {silent.length > 0 && (
        <p>
          {silent.length > SILENT_SHOWN
            ? t("recovery.silentMore", { names, n: silent.length - SILENT_SHOWN })
            : t("recovery.silent", { names })}
        </p>
      )}
    </>
  );
}

// UploadAdvance: in phase 1 an Administrator signs the EpochAdvance with
// mimas-recovery on their own computer and uploads the file (ADR-0024 п. 4,
// A2 step 9г-2). The command names this restore's values and an epoch
// above the highest known one; the panel asks for a fresh confirmation.
function UploadAdvance({ mark, report, onAccepted }: { mark: RecoveryMark; report: EvidenceReport; onAccepted: () => void }) {
  const t = useT();
  const [file, setFile] = useState<File | null>(null);
  const { attempt, box, error, busy } = useConfirmed();
  // panel_id is the fingerprint of the nodes' CA (plan Т1).
  const { state } = useLoad(() => api.nodes(1, null), []);
  const command = state.kind === "ready"
    ? [".\\mimas-recovery.exe sign -key recovery.key", `-panel-id ${state.data.ca_fingerprint}`, `-restore-id ${mark.restore_id}`,
      `-backup-sha256 ${mark.backup_sha256}`, `-from-epoch ${report.panel_epoch}`, `-to-epoch ${report.max_epoch + 1}`,
      '-reason "restore from backup" -out advance.json'].join(" ")
    : null;
  const submit = (e: FormEvent) => {
    e.preventDefault();
    void attempt(async () => {
      if (!file) {
        throw new UiError(t("advance.noFile"));
      }
      if (file.size > MAX_ADVANCE_BYTES) {
        throw new UiError(t("advance.tooLarge", { n: MAX_ADVANCE_BYTES }));
      }
      await api.advanceEpoch(await file.text());
      onAccepted();
    });
  };
  return (
    <section aria-labelledby="advance-title" className="block">
      <h2 id="advance-title">{t("advance.title")}</h2>
      <p>{t("advance.how", { max: report.max_epoch })}</p>
      {command ? <pre><code>{command}</code></pre> : state.kind === "failed" && <ErrorNote error={state.error} />}
      <p className="muted">{t("advance.key")}</p>
      <form onSubmit={submit} aria-busy={busy}>
        <div className="field">
          <label htmlFor="advance-file">{t("advance.file")}</label>
          <input id="advance-file" type="file" accept=".json,application/json"
            onChange={(e) => setFile(e.target.files && e.target.files.length > 0 ? e.target.files[0] : null)} />
        </div>
        <button type="submit" disabled={busy}>{t("advance.upload")}</button>
      </form>
      {box}
      <ErrorNote error={error} />
    </section>
  );
}

/** NodeEvidence: a node card's section with what the node reported after the restore; nothing outside recovery mode. */
export function NodeEvidence({ nodeId, role, recovery }: { nodeId: string; role: Role; recovery: Recovery }) {
  const t = useT();
  const lang = useLang();
  const { state, reload } = recovery;
  // A failed check is shown by the banner on the same page.
  if (state.kind !== "ready" || !state.data.recovery_mode || !state.data.evidence) {
    return null;
  }
  const entry = state.data.evidence.nodes.find((n) => n.node_id === nodeId);
  const mark = state.data.recovery_mode;
  const e = entry?.evidence;
  return (
    <section aria-labelledby="evidence-title" className="block">
      <h2 id="evidence-title">{t("evidence.title")}</h2>
      {mark.phase === 2 && mark.restore_id === state.data.evidence.restore_id && typeof entry?.reconciled === "boolean" &&
        <p>{t(entry.reconciled ? "finish.reconciled" : entry.unreachable ? "finish.isolated" : "finish.waiting")}</p>}
      {!entry ? (
        <p>{t("evidence.notListed")}</p>
      ) : !e ? (
        <p>{t("evidence.none")}</p>
      ) : (
        <>
          <dl className="facts">
            <dt>{t("evidence.epoch")}</dt>
            <dd>{e.control_epoch}</dd>
            <dt>{t("evidence.command")}</dt>
            <dd>{t("evidence.commandSeq", { n: e.command_seq })}</dd>
            <dt>{t("evidence.usage")}</dt>
            <dd>{t("evidence.usageSeq", { epoch: e.usage_counter_epoch, n: e.usage_seq })}</dd>
            <dt>{t("evidence.at")}</dt>
            <dd>{formatTime(lang, e.reported_at)}</dd>
          </dl>
          <table>
            <caption>{t("evidence.access")}</caption>
            <thead>
              <tr>
                <th scope="col">{t("access.col.instance")}</th>
                <th scope="col">{t("evidence.col.version")}</th>
                <th scope="col">{t("evidence.col.hash")}</th>
              </tr>
            </thead>
            <tbody>
              {e.access_states.map((a) => (
                <tr key={a.instance}>
                  <td>{a.instance}</td>
                  <td>{a.version > 0 ? a.version : t("access.notYet")}</td>
                  <td>{a.hash ? <code>{a.hash}</code> : "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
      {entry && mark.restore_id === state.data.evidence.restore_id && (
        <UnreachableNode key={mark.restore_id} entry={entry} mark={mark} role={role} reload={reload} />
      )}
    </section>
  );
}

// RightsToggle opens the list of rights left to reconcile (ADR-0024 п. 7а,
// A2 step 9е-3). It is read only when opened: the banner is on every page.
function RightsToggle({ role }: { role: Role }) {
  const t = useT();
  const [open, setOpen] = useState(false);
  return (
    <>
      <p>
        <button type="button" aria-expanded={open} onClick={() => setOpen(!open)}>
          {t(open ? "hand.hide" : "hand.show")}
        </button>
      </p>
      {open && <RightsToReconcile role={role} />}
    </>
  );
}

// RightsToReconcile: the rights that are not revoked and have no applied
// event, confirmation of the bot or hand confirmation in this restore.
// The owner's bot cannot confirm them, so an Administrator confirms each
// right on its own; there is no "confirm all".
function RightsToReconcile({ role }: { role: Role }) {
  const t = useT();
  const [chosen, setChosen] = useState<PendingRight | null>(null);
  const [done, setDone] = useState<string | null>(null);
  const list = usePaged((after) => api.pendingRights(RIGHTS_PAGE, after), (p) => p.rights, (p) => p.next_after, []);
  const admin = can.confirmRights(role);
  const name = (r: PendingRight) => `${r.integration}/${r.external_id}`;
  return (
    <section aria-labelledby="hand-title" className="block">
      <h2 id="hand-title">{t("hand.title")}</h2>
      <p>{t("hand.rule")}</p>
      {done && <Notice>{t("hand.done", { name: done })}</Notice>}
      <LoadedView state={list.state}>
        {(page) =>
          page.unreconciled === 0 ? (
            <p>{t("hand.none")}</p>
          ) : (
            <>
              <p>{t("hand.count", { n: page.unreconciled })}</p>
              <table>
                <caption>{t("hand.table")}</caption>
                <thead>
                  <tr>
                    <th scope="col">{t("hand.col.integration")}</th>
                    <th scope="col">{t("rights.col.external")}</th>
                    <th scope="col">{t("rights.col.user")}</th>
                    <th scope="col">{t("rights.col.version")}</th>
                    <th scope="col">{t("rights.col.effective")}</th>
                    {admin && <th scope="col">{t("hand.col.action")}</th>}
                  </tr>
                </thead>
                <tbody>
                  {list.items.map((r) => (
                    <tr key={r.id}>
                      <td>{r.integration}</td>
                      <td>{r.external_id}</td>
                      <td><code>{r.user_handle}</code></td>
                      <td>{r.version}</td>
                      <td>{t(`effective.${r.state}`)}</td>
                      {admin && (
                        <td>
                          <button type="button" className="link" aria-label={t("hand.confirmRight", { name: name(r) })}
                            onClick={() => { setChosen(r); setDone(null); }}>
                            {t("hand.confirm")}
                          </button>
                        </td>
                      )}
                    </tr>
                  ))}
                </tbody>
              </table>
              <More shown={list.hasMore} onMore={list.more} error={list.moreError} />
            </>
          )
        }
      </LoadedView>
      {admin && chosen && (
        <ConfirmRight key={chosen.id} right={chosen} name={name(chosen)} onCancel={() => setChosen(null)}
          onConfirmed={() => { setDone(name(chosen)); setChosen(null); list.reload(); }} />
      )}
    </section>
  );
}

// ConfirmRight: one right, at the version shown, with a reason; the panel
// asks for a fresh confirmation and refuses a right that changed meanwhile.
function ConfirmRight({ right, name, onCancel, onConfirmed }:
  { right: PendingRight; name: string; onCancel: () => void; onConfirmed: () => void }) {
  const t = useT();
  const [reason, setReason] = useState("");
  const { attempt, box, error, busy } = useConfirmed();
  const submit = (e: FormEvent) => {
    e.preventDefault();
    void attempt(async () => {
      const why = reason.trim();
      if (why === "") {
        throw new UiError(t("hand.noReason"));
      }
      if ([...why].length > MAX_REASON) {
        throw new UiError(t("hand.longReason", { n: MAX_REASON }));
      }
      await api.confirmRight(right.id, right.version, why);
      onConfirmed();
    });
  };
  return (
    <div className="block">
      <h3 id="hand-form-title">{t("hand.formTitle", { name })}</h3>
      <form onSubmit={submit} aria-labelledby="hand-form-title" aria-busy={busy}>
        <p>{t("hand.formHow", { version: right.version, state: t(`effective.${right.state}`) })}</p>
        <Field id="hand-reason" label={t("hand.reason")} value={reason} onChange={setReason} autoComplete="off"
          required={false} />
        <ErrorNote error={error} />
        <button type="submit" disabled={busy}>{t("hand.submit")}</button>{" "}
        <button type="button" className="link" onClick={onCancel}>{t("confirm.cancel")}</button>
      </form>
      {box}
    </div>
  );
}
