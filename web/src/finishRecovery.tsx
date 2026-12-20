// A2 step 9з-2, ADR-0024 §§6–7. Only the server sees the full set of
// nodes and rights. Never infer readiness from the visible pages.
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { api, ApiError, type RecoveryMode, type Role } from "./api";
import { useConfirmed } from "./confirm";
import { useT } from "./i18n";
import { can, ErrorNote } from "./ui";

function checksFor(mode: RecoveryMode, id: string) {
  const report = mode.evidence;
  const c = report?.checks;
  if (!id || mode.recovery_mode?.restore_id !== id || report?.restore_id !== id ||
      !c || typeof c.epoch_ready !== "boolean" ||
      ![c.pending_nodes, c.pending_rights, c.pending_integrations].every((n) => Number.isSafeInteger(n) && n >= 0)) {
    return null;
  }
  const epoch = mode.recovery_mode.phase === 2 && c.epoch_ready;
  return { ...c, epoch, ready: epoch && c.pending_nodes === 0 && c.pending_rights === 0 && c.pending_integrations === 0 };
}

type Props = {
  mode: RecoveryMode;
  role: Role;
  refresh: (result?: "finished" | "changed") => void;
};

export function FinishRecovery({ mode, role, refresh }: Props) {
  const t = useT();
  const [review, setReview] = useState(false);
  const opener = useRef<HTMLButtonElement>(null);
  const consequences = useRef<HTMLParagraphElement>(null);
  const confirm = useRef<HTMLButtonElement>(null);
  const submitting = useRef(false);
  const returnFocus = useRef(false);
  const wasReviewing = useRef(false);
  useLayoutEffect(() => {
    // Replacing the opener otherwise leaves keyboard focus on the page
    // body. Read the consequences first, and return only after a review
    // was cancelled, never on the initial render or an async retry.
    if (review) consequences.current?.focus();
    else if (wasReviewing.current) opener.current?.focus();
    wasReviewing.current = review;
  }, [review]);
  const { attempt, box, error, busy } = useConfirmed();
  useEffect(() => {
    // Remember an actual focus move even if that target later disappears
    // or blurs to body. Never undo the user's navigation after a request.
    const moved = (event: FocusEvent) => {
      if (event.target !== confirm.current) returnFocus.current = false;
    };
    document.addEventListener("focusin", moved);
    return () => document.removeEventListener("focusin", moved);
  }, []);
  useLayoutEffect(() => {
    if (busy) return;
    // Native disabled controls can lose focus to body while waiting. Return
    // only a focus owned by this submission, after re-enabling, not into TOTP.
    if (error !== null && !box && returnFocus.current && document.activeElement === document.body) confirm.current?.focus();
    returnFocus.current = false;
  }, [busy, box, error]);
  const mark = mode.recovery_mode;
  if (!mark) return null;
  const id = mark.restore_id;
  const checks = checksFor(mode, id);
  const locked = busy || !!box;
  const submit = () => {
    if (submitting.current || locked || !review || !checks?.ready || !can.finishRecovery(role)) return;
    submitting.current = true;
    returnFocus.current = document.activeElement === confirm.current;
    void attempt(async () => {
      // Re-read on the TOTP retry too. The POST still binds the decision
      // to the original restore, even if a new one starts during the call.
      if (!checksFor(await api.recoveryMode(), id)?.ready) {
        refresh("changed");
        return;
      }
      try {
        const reply = await api.finishRecovery(id);
        refresh(reply.finished === true && reply.restore_id === id ? "finished" : "changed");
      } catch (err) {
        if (!(err instanceof ApiError && err.status === 409)) throw err;
        refresh("changed");
      }
    }).finally(() => { submitting.current = false; });
  };
  const rows = checks && [
    [t("finish.epoch"), checks.epoch ? 0 : null],
    [t("finish.nodes"), checks.pending_nodes],
    [t("finish.rights"), checks.pending_rights],
    [t("finish.integrations"), checks.pending_integrations],
  ] as const;
  return (
    <section className="finish" aria-labelledby="finish-title">
      <div className="finish-bar">
        <h2 id="finish-title">{t("finish.title")}</h2>
        <button type="button" className="link" disabled={locked} onClick={() => refresh()}>{t("finish.refresh")}</button>
      </div>
      {rows ? (
        <ul className="finish-checks">
          {rows.map(([label, n]) => (
            <li key={label}>
              <span>{label}</span>
              <strong><span aria-hidden="true">{n === 0 ? "✓ " : "○ "}</span>
                {n === 0 ? t("finish.ready") : n === null ? t("finish.pending") : t("finish.left", { n })}
              </strong>
            </li>
          ))}
        </ul>
      ) : <p>{t("finish.unavailable")}</p>}
      {!!checks?.pending_integrations && <p>{t("finish.bot")}</p>}
      {mark.phase === 2 && can.finishRecovery(role) && (
        review && checks?.ready ? (
          <div aria-busy={busy}>
            <p id="finish-effect" ref={consequences} tabIndex={-1}>{t("finish.effect")}</p>
            <div className="finish-bar">
              <button type="button" ref={confirm} disabled={locked} aria-describedby="finish-effect" onClick={submit}>{t("finish.confirm")}</button>
              <button type="button" className="link" disabled={locked} onClick={() => setReview(false)}>{t("confirm.cancel")}</button>
            </div>
            {box}
            <ErrorNote error={error} />
          </div>
        ) : (
          <button type="button" ref={opener} disabled={!checks?.ready} onClick={() => setReview(true)}>{t("finish.open")}</button>
        )
      )}
    </section>
  );
}
