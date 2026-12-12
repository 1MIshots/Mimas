// A fresh TOTP confirmation of this session for dangerous operations
// (ADR-0023 п. 16): the operation is tried; if the panel answers 403
// confirmation_required, the code is asked, the session confirmed, and the
// same operation tried again. The panel decides what is dangerous.
import { useId, useState, type FormEvent } from "react";
import { api, ApiError } from "./api";
import { useLang, useT } from "./i18n";
import { ErrorNote, Field, Notice } from "./ui";

export function useConfirmed() {
  const [pending, setPending] = useState<{ run: () => Promise<void>; why: ApiError } | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);

  /** attempt runs the operation; a request for confirmation opens the box. */
  const attempt = async (run: () => Promise<void>) => {
    setError(null);
    setBusy(true);
    try {
      await run();
    } catch (err) {
      if (err instanceof ApiError && err.code === "confirmation_required") {
        setPending({ run, why: err });
      } else {
        setError(err);
      }
    } finally {
      setBusy(false);
    }
  };

  const box = pending && (
    <ConfirmBox
      why={pending.why}
      onCancel={() => setPending(null)}
      onConfirmed={async () => {
        const run = pending.run;
        setPending(null);
        await attempt(run);
      }}
    />
  );
  return { attempt, box, error, busy };
}

function ConfirmBox({ why, onCancel, onConfirmed }: { why: ApiError; onCancel: () => void; onConfirmed: () => Promise<void> }) {
  // The recovery banner and the node card may both be awaiting a code.
  const id = useId();
  const t = useT();
  const lang = useLang();
  const [code, setCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await api.confirm(code.trim());
    } catch (err) {
      setError(err);
      setBusy(false);
      return;
    }
    setBusy(false);
    await onConfirmed();
  };
  return (
    <section aria-labelledby={id} className="note">
      <h3 id={id}>{t("confirm.title")}</h3>
      {why.text && <Notice>{why.text[lang]}</Notice>}
      <form onSubmit={submit} aria-busy={busy}>
        <Field id={id + "-code"} label={t("second.code")} value={code} onChange={setCode} autoComplete="one-time-code"
          inputMode="numeric" />
        <ErrorNote error={error} />
        <button type="submit" disabled={busy}>{t("confirm.submit")}</button>{" "}
        <button type="button" className="link" onClick={onCancel}>{t("confirm.cancel")}</button>
      </form>
    </section>
  );
}
