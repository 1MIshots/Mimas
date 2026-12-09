// The recovery mode banner (ADR-0024 п. 3): after a restore from a backup
// the panel hands nothing out to the nodes until the reconciliation. Every
// page says so, with the copy it came from and the next step. A failed
// check is shown as a failure, never taken for "not in recovery mode".
import { api, type EvidenceReport } from "./api";
import { useLang, useT } from "./i18n";
import { formatTime, useLoad } from "./ui";

/** The banner names at most this many silent nodes. */
const SILENT_SHOWN = 10;

export function RecoveryBanner() {
  const t = useT();
  const lang = useLang();
  const { state } = useLoad(api.recoveryMode, []);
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
  return (
    <section aria-label={t("recovery.title")} className="note note-warn">
      <p>{t("recovery.title")}</p>
      <p>{t("recovery.restored", { time: formatTime(lang, mark.backup_created_at) })}</p>
      <p>{t(mark.phase === 2 ? "recovery.phase2" : "recovery.phase1")}</p>
      {state.data.evidence && <Collected report={state.data.evidence} />}
      <p>{t("recovery.next")}</p>
      <p className="muted">{t("recovery.id", { id: mark.restore_id })}</p>
      <p className="muted">{t("recovery.sha256", { sha: mark.backup_sha256 })}</p>
    </section>
  );
}

// Collected: how many nodes reported, the highest known epoch (the new one
// must exceed it, ADR-0024 п. 4) and which listed nodes are silent.
function Collected({ report }: { report: EvidenceReport }) {
  const t = useT();
  const silent = report.nodes.filter((n) => n.evidence === null).map((n) => n.name);
  const names = silent.slice(0, SILENT_SHOWN).join(", ");
  return (
    <>
      <p>{t("recovery.reported", { reported: report.nodes_reported, total: report.nodes_total })}</p>
      <p>{t("recovery.maxEpoch", { max: report.max_epoch, panel: report.panel_epoch })}</p>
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
