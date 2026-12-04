// Small shared pieces of the screens: the error note, a heading that takes
// the focus when a screen opens (screen readers hear where they are), and a
// labelled text field.
import { useEffect, useRef, type ReactNode } from "react";
import { ApiError, NetworkError } from "./api";
import { useLang, useT } from "./i18n";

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
