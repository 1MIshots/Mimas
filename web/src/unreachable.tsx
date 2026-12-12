// A2 step 9ж-2, ADR-0024 §7. A declaration belongs to one restore.
// Keep it visible as history even if the node later reports evidence.
import { useState, type FormEvent } from "react";
import { api, type Declaration, type NodeEvidence, type RecoveryMark, type Role } from "./api";
import { useConfirmed } from "./confirm";
import { useLang, useT } from "./i18n";
import { can, ErrorNote, Field, formatTime, Notice, UiError } from "./ui";

const MAX_REASON = 500; // recovery.MaxReason, in Unicode code points

type Props = { entry: NodeEvidence; mark: RecoveryMark; role: Role; reload: () => void };

export function UnreachableNode({ entry, mark, role, reload }: Props) {
  const t = useT();
  const lang = useLang();
  const [result, setResult] = useState<Declaration | null>(null);
  const [open, setOpen] = useState(false);
  const record = result ?? entry.unreachable;
  if (record) {
    return (
      <div className="note declaration">
        {result && <Notice>{t(result.already ? "unreachable.already" : "unreachable.saved")}</Notice>}
        <h3>{t("unreachable.title")}</h3>
        <p>{t("unreachable.by", { time: formatTime(lang, record.declared_at), id: record.declared_by })}</p>
        <p><strong>{t("hand.reason")}</strong> · {record.reason}</p>
        <p>{t("unreachable.rights", { n: record.uncertain_rights })}</p>
        <p>{record.leases_until === null
          ? t("unreachable.noLeases")
          : t("unreachable.until", { time: formatTime(lang, record.leases_until) })}</p>
        <button type="button" className="link" onClick={reload}>{t("data.refresh")}</button>
      </div>
    );
  }
  if (mark.phase !== 2 || !can.declareUnreachable(role) || entry.evidence !== null || entry.unreachable !== null) {
    return null;
  }
  return open
    ? <Declare entry={entry} restoreId={mark.restore_id} onDone={setResult} onCancel={() => setOpen(false)} reload={reload} />
    : <button type="button" onClick={() => setOpen(true)}>{t("unreachable.open")}</button>;
}

function Declare({ entry, restoreId, onDone, onCancel, reload }: {
  entry: NodeEvidence; restoreId: string; onDone: (result: Declaration) => void; onCancel: () => void; reload: () => void;
}) {
  const t = useT();
  const [reason, setReason] = useState("");
  const [changed, setChanged] = useState(false);
  const { attempt, box, error, busy } = useConfirmed();
  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (busy || box) return;
    void attempt(async () => {
      const why = reason.trim();
      if (!why) throw new UiError(t("unreachable.noReason"));
      if ([...why].length > MAX_REASON) throw new UiError(t("hand.longReason", { n: MAX_REASON }));

      // Check again on the TOTP retry too: the node may have returned
      // or a different restore may have started while the form was open.
      const current = await api.recoveryMode();
      const node = current.evidence?.nodes.find((n) => n.node_id === entry.node_id);
      if (current.recovery_mode?.restore_id !== restoreId || current.recovery_mode.phase !== 2 ||
          current.evidence?.restore_id !== restoreId || node?.evidence !== null || node.unreachable !== null) {
        setChanged(true);
        return;
      }
      const reply = await api.declareUnreachable(entry.node_id, why);
      if (!reply.declared || reply.node_id !== entry.node_id || reply.restore_id !== restoreId) {
        setChanged(true);
        return;
      }
      onDone(reply);
    });
  };
  if (changed) {
    return (
      <div className="note note-warn" role="alert">
        <p>{t("unreachable.changed")}</p>
        <button type="button" onClick={reload}>{t("data.refresh")}</button>
      </div>
    );
  }
  return (
    <div className="note note-warn">
      <h3 id="declare-title">{t("unreachable.ask", { name: entry.name })}</h3>
      <p>{t("unreachable.warning")}</p>
      <form aria-labelledby="declare-title" onSubmit={submit} aria-busy={busy}>
        <fieldset disabled={busy || !!box}>
          <Field id="declare-reason" label={t("hand.reason")} value={reason} onChange={setReason} autoComplete="off" required={false} />
          <button type="submit">{t("unreachable.submit")}</button>{" "}
          <button type="button" className="link" onClick={onCancel}>{t("confirm.cancel")}</button>
        </fieldset>
        <ErrorNote error={error} />
      </form>
      {box}
    </div>
  );
}
