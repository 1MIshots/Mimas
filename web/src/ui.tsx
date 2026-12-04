// Small shared pieces of the screens: the error note, a heading that takes
// the focus when a screen opens (screen readers hear where they are), and a
// labelled text field.
import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { ApiError, NetworkError, type Role } from "./api";
import { useLang, useT, type Lang } from "./i18n";

/** What the UI offers to a role; the server checks it again (plan A2 step 3). */
export const can = {
  writeNodes: (role: Role) => role === "administrator" || role === "operator",
  acknowledgeAlerts: (role: Role) => role === "administrator",
};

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
