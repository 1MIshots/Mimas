// The screens of signing in (plan A2 step 6, ADR-0023): first start, the
// password, the second factor, turning TOTP on and the recovery codes, and
// the signed-in shell.
import { useEffect, useState, type FormEvent } from "react";
import qrcode from "qrcode-generator";
import { api, type Enrollment, type SessionReply, type WhoAmI } from "./api";
import { useT } from "./i18n";
import { ErrorNote, Field, Notice, ScreenTitle } from "./ui";

function useSubmit<T>(run: () => Promise<T>, done: (v: T) => void) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      done(await run());
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  };
  return { busy, error, submit };
}

export function LoginScreen({ notice, onSession, onSetup }: {
  notice: string | null;
  onSession: (s: SessionReply) => void;
  onSetup: () => void;
}) {
  const t = useT();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const { busy, error, submit } = useSubmit(() => api.login(username, password), (s) => {
    setPassword("");
    onSession(s);
  });
  return (
    <section aria-labelledby="screen-title">
      <ScreenTitle>{t("login.title")}</ScreenTitle>
      {notice && <Notice>{notice}</Notice>}
      <form onSubmit={submit} aria-busy={busy}>
        <Field id="login-username" label={t("login.username")} value={username} onChange={setUsername} autoComplete="username" />
        <Field id="login-password" label={t("login.password")} value={password} onChange={setPassword} type="password"
          autoComplete="current-password" />
        <ErrorNote error={error} />
        <button type="submit" disabled={busy}>{t("login.submit")}</button>
      </form>
      <p>
        <button type="button" className="link" onClick={onSetup}>{t("login.toSetup")}</button>
      </p>
    </section>
  );
}

export function SecondFactorScreen({ onSession, onCancel }: { onSession: (s: SessionReply) => void; onCancel: () => void }) {
  const t = useT();
  const [recovery, setRecovery] = useState(false);
  const [code, setCode] = useState("");
  const { busy, error, submit } = useSubmit(
    () => api.secondFactor(recovery ? { recovery_code: code.trim() } : { code: code.trim() }),
    onSession,
  );
  return (
    <section aria-labelledby="screen-title">
      <ScreenTitle>{t("second.title")}</ScreenTitle>
      <form onSubmit={submit} aria-busy={busy}>
        {recovery ? (
          <Field id="second-recovery" label={t("second.recoveryCode")} value={code} onChange={setCode} autoComplete="off" />
        ) : (
          <Field id="second-code" label={t("second.code")} value={code} onChange={setCode} autoComplete="one-time-code"
            inputMode="numeric" />
        )}
        <ErrorNote error={error} />
        <button type="submit" disabled={busy}>{t("second.submit")}</button>
      </form>
      <p>
        <button type="button" className="link" onClick={() => { setRecovery(!recovery); setCode(""); }}>
          {recovery ? t("second.useCode") : t("second.useRecovery")}
        </button>
      </p>
      <p>
        <button type="button" className="link" onClick={onCancel}>{t("second.cancel")}</button>
      </p>
    </section>
  );
}

export function SetupScreen({ onBack }: { onBack: () => void }) {
  const t = useT();
  const [token, setToken] = useState("");
  const [username, setUsername] = useState("admin");
  const [password, setPassword] = useState("");
  const [done, setDone] = useState(false);
  const { busy, error, submit } = useSubmit(() => api.setup(token.trim(), username, password), () => {
    setToken("");
    setPassword("");
    setDone(true);
  });
  return (
    <section aria-labelledby="screen-title">
      <ScreenTitle>{t("setup.title")}</ScreenTitle>
      {done ? (
        <Notice>{t("setup.done")}</Notice>
      ) : (
        <>
          <p>{t("setup.intro")}</p>
          <form onSubmit={submit} aria-busy={busy}>
            <Field id="setup-token" label={t("setup.token")} value={token} onChange={setToken} autoComplete="off" />
            <Field id="setup-username" label={t("setup.username")} value={username} onChange={setUsername} autoComplete="username" />
            <Field id="setup-password" label={t("setup.password")} value={password} onChange={setPassword} type="password"
              autoComplete="new-password" />
            <ErrorNote error={error} />
            <button type="submit" disabled={busy}>{t("setup.submit")}</button>
          </form>
        </>
      )}
      <p>
        <button type="button" className="link" onClick={onBack}>{t("setup.back")}</button>
      </p>
    </section>
  );
}

/** qrImage draws the otpauth URI as a data: image (img-src allows data:). */
export function qrImage(uri: string): string {
  const qr = qrcode(0, "M");
  qr.addData(uri);
  qr.make();
  return qr.createDataURL(4, 4);
}

export function EnrollScreen({ onCodes, onCancel }: { onCodes: (codes: string[]) => void; onCancel: () => void }) {
  const t = useT();
  const [enrollment, setEnrollment] = useState<Enrollment | null>(null);
  const [startError, setStartError] = useState<unknown>(null);
  const [code, setCode] = useState("");
  useEffect(() => {
    let live = true;
    api.startEnrollment().then((e) => live && setEnrollment(e), (err) => live && setStartError(err));
    return () => {
      live = false;
    };
  }, []);
  const { busy, error, submit } = useSubmit(() => api.confirmEnrollment(code.trim()), (r) => onCodes(r.recovery_codes));
  return (
    <section aria-labelledby="screen-title">
      <ScreenTitle>{t("enroll.title")}</ScreenTitle>
      <p>{t("enroll.intro")}</p>
      <ErrorNote error={startError} />
      {enrollment ? (
        <>
          <img className="qr" src={qrImage(enrollment.otpauth_uri)} alt={t("enroll.qrAlt")} />
          <p>
            {t("enroll.secret")}: <code className="secret">{enrollment.secret}</code>
          </p>
          <form onSubmit={submit} aria-busy={busy}>
            <Field id="enroll-code" label={t("enroll.code")} value={code} onChange={setCode} autoComplete="one-time-code"
              inputMode="numeric" />
            <ErrorNote error={error} />
            <button type="submit" disabled={busy}>{t("enroll.confirm")}</button>
          </form>
        </>
      ) : (
        !startError && <p role="status">{t("app.loading")}</p>
      )}
      <p>
        <button type="button" className="link" onClick={onCancel}>{t("second.cancel")}</button>
      </p>
    </section>
  );
}

export function CodesScreen({ codes, onDone }: { codes: string[]; onDone: () => void }) {
  const t = useT();
  return (
    <section aria-labelledby="screen-title">
      <ScreenTitle>{t("codes.title")}</ScreenTitle>
      <p>{t("codes.intro")}</p>
      <ol className="codes">
        {codes.map((c) => (
          <li key={c}><code>{c}</code></li>
        ))}
      </ol>
      <button type="button" onClick={onDone}>{t("codes.done")}</button>
    </section>
  );
}

export function ShellScreen({ me, onLogout }: { me: WhoAmI; onLogout: () => void }) {
  const t = useT();
  return (
    <section aria-labelledby="screen-title">
      <ScreenTitle>{t("app.title")}</ScreenTitle>
      <dl className="account">
        <dt>{t("shell.signedIn")}</dt>
        <dd>{me.username}</dd>
        <dt>{t("shell.role")}</dt>
        <dd>{t(`role.${me.role}`)}</dd>
      </dl>
      <button type="button" onClick={onLogout}>{t("shell.logout")}</button>
    </section>
  );
}
