// The recovery mode banner (ADR-0024 п. 3): after a restore from a backup
// the panel hands nothing out to the nodes until the reconciliation. Every
// page says so, with the copy it came from and the next step. A failed
// check is shown as a failure, never taken for "not in recovery mode".
import { api } from "./api";
import { useLang, useT } from "./i18n";
import { formatTime, useLoad } from "./ui";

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
      <p>{t("recovery.next")}</p>
      <p className="muted">{t("recovery.id", { id: mark.restore_id })}</p>
      <p className="muted">{t("recovery.sha256", { sha: mark.backup_sha256 })}</p>
    </section>
  );
}
