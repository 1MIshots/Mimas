// The recovery mode banner (ADR-0024 п. 3): after a restore from a backup
// the panel hands nothing out to the nodes until the reconciliation. Every
// page says so, with the copy it came from and the next step. A failed
// check is shown as a failure, never taken for "not in recovery mode".
import { useState, type FormEvent } from "react";
import { api, type EvidenceReport, type RecoveryMark, type Role } from "./api";
import { useConfirmed } from "./confirm";
import { useLang, useT } from "./i18n";
import { can, ErrorNote, formatTime, UiError, useLoad } from "./ui";

/** The largest signed EpochAdvance (epochadvance.MaxSize). */
const MAX_ADVANCE_BYTES = 4096;

/** The banner names at most this many silent nodes. */
const SILENT_SHOWN = 10;

export function RecoveryBanner({ role }: { role: Role }) {
  const t = useT();
  const lang = useLang();
  const { state, reload } = useLoad(api.recoveryMode, []);
  if (state.kind === "failed") {
    return (
      <div className="note note-error" role="alert">
        <p>{t("recovery.failed")}</p>
      </div>
    );
  }
  if (state.kind !== "ready" || state.data.recovery_mode === null) {
    return null;
  }
  const mark = state.data.recovery_mode;
  const evidence = state.data.evidence;
  return (
    <section aria-label={t("recovery.title")} className="note note-warn">
      <p>{t("recovery.title")}</p>
      <p>{t("recovery.restored", { time: formatTime(lang, mark.backup_created_at) })}</p>
      <p>{t(mark.phase === 2 ? "recovery.phase2" : "recovery.phase1")}</p>
      {evidence && <Collected report={evidence} phase={mark.phase} />}
      <p>{t("recovery.next")}</p>
      {evidence && mark.phase === 1 && can.advanceEpoch(role) && <UploadAdvance mark={mark} report={evidence} onAccepted={reload} />}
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
export function NodeEvidence({ nodeId }: { nodeId: string }) {
  const t = useT();
  const lang = useLang();
  const { state } = useLoad(api.recoveryMode, []);
  // A failed check is shown by the banner on the same page.
  if (state.kind !== "ready" || !state.data.recovery_mode || !state.data.evidence) {
    return null;
  }
  const entry = state.data.evidence.nodes.find((n) => n.node_id === nodeId);
  const e = entry?.evidence;
  return (
    <section aria-labelledby="evidence-title" className="block">
      <h2 id="evidence-title">{t("evidence.title")}</h2>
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
    </section>
  );
}
