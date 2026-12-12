// Small shared pieces of the screens: the error note, a heading that takes
// the focus when a screen opens (screen readers hear where they are), and a
// labelled text field.
import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { ApiError, NetworkError, type Role } from "./api";
import { translate, useLang, useT, type Lang, type TextKey } from "./i18n";

/** What the UI offers to a role; the server checks it again (plan A2 step 3). */
export const can = {
  writeNodes: (role: Role) => role === "administrator" || role === "operator",
  acknowledgeAlerts: (role: Role) => role === "administrator",
  exportAudit: (role: Role) => role === "administrator",
  advanceEpoch: (role: Role) => role === "administrator",
  finishRecovery: (role: Role) => role === "administrator",
  declareUnreachable: (role: Role) => role === "administrator",
  confirmRights: (role: Role) => role === "administrator",
  manageAccounts: (role: Role) => role === "administrator",
  manageTokens: (role: Role) => role === "administrator",
};

/** formatBytes: binary units (KiB = 1024 B), one decimal at most. */
export function formatBytes(lang: Lang, n: number): string {
  let unit = 0;
  let value = n;
  while (value >= 1024 && unit < 4) {
    value /= 1024;
    unit++;
  }
  const number = new Intl.NumberFormat(lang === "ru" ? "ru-RU" : "en-GB", { maximumFractionDigits: 1 }).format(value);
  return `${number} ${translate(lang, `bytes.${unit}` as TextKey)}`;
}

/**
 * usePaged reads the first page and, on more(), the next ones; the cursor
 * is the panel's next_after. A failure of the first page is the state's;
 * a failure of a later page keeps the rows already shown.
 */
export function usePaged<R, T>(read: (after: string | null) => Promise<R>, rows: (r: R) => T[], next: (r: R) => string | null,
  deps: unknown[]) {
  const [items, setItems] = useState<T[]>([]);
  const [after, setAfter] = useState<string | null>(null);
  const [moreError, setMoreError] = useState<unknown>(null);
  const { state, reload } = useLoad(async () => {
    const page = await read(null);
    setItems(rows(page));
    setAfter(next(page));
    setMoreError(null);
    return page;
  }, deps);
  const more = async () => {
    setMoreError(null);
    try {
      const page = await read(after);
      setItems((list) => [...list, ...rows(page)]);
      setAfter(next(page));
    } catch (err) {
      setMoreError(err);
    }
  };
  return { state, reload, items, hasMore: after !== null, more, moreError };
}

/** More: the button for the next page and the error of the last try. */
export function More({ shown, onMore, error }: { shown: boolean; onMore: () => void; error: unknown }) {
  const t = useT();
  return (
    <>
      <ErrorNote error={error} />
      {shown && <button type="button" onClick={onMore}>{t("list.more")}</button>}
    </>
  );
}

export function formatTime(lang: Lang, iso: string): string {
  return new Intl.DateTimeFormat(lang === "ru" ? "ru-RU" : "en-GB", { dateStyle: "medium", timeStyle: "medium" })
    .format(new Date(iso));
}

export type Loaded<T> =
  | { kind: "loading" }
  | { kind: "failed"; error: unknown }
  | { kind: "ready"; data: T; at: Date };

/** useLoad reads data once and again on reload(); a failure is kept apart from empty data. */
export function useLoad<T>(read: () => Promise<T>, deps: unknown[]) {
  const [state, setState] = useState<Loaded<T>>({ kind: "loading" });
  const [round, setRound] = useState(0);
  // deps name what the read depends on (a node's id).
  const stable = useCallback(read, deps);
  useEffect(() => {
    let live = true;
    setState({ kind: "loading" });
    stable().then(
      (data) => live && setState({ kind: "ready", data, at: new Date() }),
      (error) => live && setState({ kind: "failed", error }),
    );
    return () => {
      live = false;
    };
  }, [stable, round]);
  return { state, reload: () => setRound((r) => r + 1) };
}

/** Loading, a failure or the data: the three never look alike. */
export function LoadedView<T>({ state, children }: { state: Loaded<T>; children: (data: T) => ReactNode }) {
  const t = useT();
  if (state.kind === "loading") {
    return <p role="status">{t("app.loading")}</p>;
  }
  if (state.kind === "failed") {
    return <ErrorNote error={state.error} />;
  }
  return <>{children(state.data)}</>;
}

/** UiError: a mistake the page itself finds before asking the panel; its message is already in the user's language. */
export class UiError extends Error {}

export function ErrorNote({ error }: { error: unknown }) {
  const t = useT();
  const lang = useLang();
  if (!error) {
    return null;
  }
  const lines: string[] = [];
  if (error instanceof ApiError && error.text) {
    lines.push(error.text[lang]);
    if (error.next) {
      lines.push(error.next[lang]);
    }
    if (error.retryAfter) {
      lines.push(t("error.retryAfter", { n: error.retryAfter }));
    }
  } else if (error instanceof UiError) {
    lines.push(error.message);
  } else if (error instanceof NetworkError) {
    lines.push(t("error.network"));
  } else {
    lines.push(t("error.unexpected"));
  }
  return (
    <div className="note note-error" role="alert">
      {lines.map((line) => (
        <p key={line}>{line}</p>
      ))}
    </div>
  );
}

export function Notice({ children }: { children: ReactNode }) {
  return (
    <div className="note" role="status">
      <p>{children}</p>
    </div>
  );
}

export function ScreenTitle({ children }: { children: ReactNode }) {
  const ref = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    ref.current?.focus();
  }, []);
  return (
    <h1 id="screen-title" ref={ref} tabIndex={-1}>
      {children}
    </h1>
  );
}

/**
 * FocusedHeading: the heading of a block that appears away from the button
 * that opened it (below a long list, above a form); it takes the focus when
 * it appears, so the block is seen and its name is heard.
 */
export function FocusedHeading({ id, children }: { id: string; children: ReactNode }) {
  const ref = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    ref.current?.focus();
  }, []);
  return (
    <h3 id={id} ref={ref} tabIndex={-1}>
      {children}
    </h3>
  );
}

type FieldProps = {
  id: string;
  label: string;
  value: string;
  onChange: (v: string) => void;
  type?: "text" | "password";
  autoComplete: string;
  inputMode?: "numeric" | "text";
  required?: boolean;
};

export function Field({ id, label, value, onChange, type = "text", autoComplete, inputMode, required = true }: FieldProps) {
  return (
    <div className="field">
      <label htmlFor={id}>{label}</label>
      <input
        id={id}
        type={type}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        autoComplete={autoComplete}
        inputMode={inputMode}
        required={required}
        spellCheck={false}
        autoCapitalize="off"
      />
    </div>
  );
}
