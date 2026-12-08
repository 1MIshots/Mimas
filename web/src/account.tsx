// Settings, step 6г-1 (ADR-0023): the caller's own account — the password,
// TOTP and its recovery codes, another authenticator app — and, for an
// Administrator, the accounts and their roles. Dangerous operations go
// through the panel's fresh TOTP confirmation (useConfirmed); passwords,
// keys and codes live only in this page's state and are dropped once used.
import { useState, type FormEvent } from "react";
import { api, type Admin, type Enrollment, type Role, type WhoAmI } from "./api";
import { useConfirmed } from "./confirm";
import { useLang, useT } from "./i18n";
import { qrImage } from "./screens";
import { ErrorNote, Field, formatTime, LoadedView, Notice, UiError, useLoad } from "./ui";

/** Few recovery codes left: the UI asks to issue new ones. */
export const FEW_CODES = 3;
const roles: Role[] = ["administrator", "operator", "read_only"];

export function MyAccount() {
  const t = useT();
  return (
    <section aria-labelledby="my-title" className="block">
      <h2 id="my-title">{t("my.title")}</h2>
      <PasswordForm />
      <Totp />
    </section>
  );
}

function PasswordForm() {
  const t = useT();
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [again, setAgain] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [done, setDone] = useState(false);
  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setDone(false);
    setError(null);
    if (next !== again) {
      setError(new UiError(t("password.mismatch")));
      return;
    }
    setBusy(true);
    try {
      await api.changePassword(current, next);
      setCurrent("");
      setNext("");
      setAgain("");
      setDone(true);
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  };
  return (
    <form onSubmit={submit} aria-labelledby="password-title" aria-busy={busy}>
      <h3 id="password-title">{t("password.title")}</h3>
      <Field id="password-current" label={t("password.current")} value={current} onChange={setCurrent} type="password"
        autoComplete="current-password" />
      <Field id="password-new" label={t("password.new")} value={next} onChange={setNext} type="password"
        autoComplete="new-password" />
      <Field id="password-again" label={t("password.again")} value={again} onChange={setAgain} type="password"
        autoComplete="new-password" />
      <ErrorNote error={error} />
      {done && <Notice>{t("password.done")}</Notice>}
      <button type="submit" disabled={busy}>{t("password.title")}</button>
    </form>
  );
}

type Codes = { codes: string[]; why: "replaced" | "rebound" };

function Totp() {
  const t = useT();
  const status = useLoad(() => api.totp(), []);
  const [codes, setCodes] = useState<Codes | null>(null);
  const [enrollment, setEnrollment] = useState<Enrollment | null>(null);
  const issue = useConfirmed();
  const bind = useConfirmed();
  const issueCodes = () => {
    setCodes(null);
    void issue.attempt(async () => {
      const r = await api.newRecoveryCodes();
      setCodes({ codes: r.recovery_codes, why: "replaced" });
      status.reload();
    });
  };
  const startBinding = () => {
    setCodes(null);
    void bind.attempt(async () => setEnrollment(await api.startEnrollment()));
  };
  return (
    <section aria-labelledby="totp-title">
      <h3 id="totp-title">{t("totp.title")}</h3>
      <LoadedView state={status.state}>
        {(s) => (
          <>
            <p>{s.enabled ? t("totp.on") : t("totp.off")} {t("totp.codesLeft", { n: s.recovery_codes_left })}</p>
            {s.enabled && s.recovery_codes_left <= FEW_CODES && <p className="note note-warn">{t("totp.fewCodes")}</p>}
          </>
        )}
      </LoadedView>
      {codes && <NewCodes codes={codes} onDone={() => setCodes(null)} />}
      {enrollment ? (
        <Binding
          enrollment={enrollment}
          onCancel={() => setEnrollment(null)}
          onBound={(list) => {
            setEnrollment(null);
            setCodes({ codes: list, why: "rebound" });
            status.reload();
          }}
        />
      ) : (
        <p className="actions">
          <button type="button" onClick={issueCodes} disabled={issue.busy}>{t("totp.newCodes")}</button>{" "}
          <button type="button" onClick={startBinding} disabled={bind.busy}>{t("totp.bind")}</button>
        </p>
      )}
      {issue.box}
      {bind.box}
      <ErrorNote error={issue.error} />
      <ErrorNote error={bind.error} />
    </section>
  );
}

function NewCodes({ codes, onDone }: { codes: Codes; onDone: () => void }) {
  const t = useT();
  return (
    <div className="note">
      <p>{codes.why === "rebound" ? t("totp.rebound") : t("totp.replaced")}</p>
      <ol className="codes" aria-label={t("totp.codesList")}>
        {codes.codes.map((c) => (
          <li key={c}><code>{c}</code></li>
        ))}
      </ol>
      <button type="button" onClick={onDone}>{t("totp.codesSaved")}</button>
    </div>
  );
}

function Binding({ enrollment, onCancel, onBound }: {
  enrollment: Enrollment;
  onCancel: () => void;
  onBound: (codes: string[]) => void;
}) {
  const t = useT();
  const [code, setCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const r = await api.confirmEnrollment(code.trim());
      onBound(r.recovery_codes);
    } catch (err) {
      setError(err);
      setBusy(false);
    }
  };
  return (
    <div className="binding">
      <p>{t("bind.intro")}</p>
      <img className="qr" src={qrImage(enrollment.otpauth_uri)} alt={t("enroll.qrAlt")} />
      <p>
        {t("enroll.secret")}: <code className="secret">{enrollment.secret}</code>
      </p>
      <form onSubmit={submit} aria-busy={busy}>
        <Field id="bind-code" label={t("bind.code")} value={code} onChange={setCode} autoComplete="one-time-code"
          inputMode="numeric" />
        <ErrorNote error={error} />
        <button type="submit" disabled={busy}>{t("bind.confirm")}</button>{" "}
        <button type="button" className="link" onClick={onCancel}>{t("bind.cancel")}</button>
      </form>
    </div>
  );
}

export function Accounts({ me, onEnded }: { me: WhoAmI; onEnded: () => void }) {
  const t = useT();
  const lang = useLang();
  const list = useLoad(() => api.admins(), []);
  const [open, setOpen] = useState<Admin | null>(null);
  const [done, setDone] = useState<string | null>(null);
  const changed = (self: boolean) => {
    if (self) {
      onEnded();
      return;
    }
    setOpen(null);
    setDone(t("account.changed"));
    list.reload();
  };
  return (
    <section aria-labelledby="accounts-title" className="block">
      <h2 id="accounts-title">{t("accounts.title")}</h2>
      <p>{t("accounts.intro")}</p>
      {done && <Notice>{done}</Notice>}
      <LoadedView state={list.state}>
        {({ admins }) => (
          <table>
            <caption className="sr-only">{t("accounts.title")}</caption>
            <thead>
              <tr>
                <th scope="col">{t("accounts.col.name")}</th>
                <th scope="col">{t("accounts.col.role")}</th>
                <th scope="col">{t("accounts.col.created")}</th>
                <th scope="col">{t("accounts.col.state")}</th>
              </tr>
            </thead>
            <tbody>
              {admins.map((a) => (
                <tr key={a.id}>
                  <td>
                    <button type="button" className="link" onClick={() => setOpen(a)}>{a.username}</button>
                    {a.id === me.admin_id && <span className="muted"> ({t("accounts.you")})</span>}
                  </td>
                  <td>{t(`role.${a.role}`)}</td>
                  <td>{formatTime(lang, a.created_at)}</td>
                  <td>{a.disabled_at ? t("accounts.disabled", { at: formatTime(lang, a.disabled_at) }) : t("accounts.active")}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </LoadedView>
      {open && (
        <AccountCard key={open.id} admin={open} self={open.id === me.admin_id} onChanged={changed} onClose={() => setOpen(null)} />
      )}
      <CreateAccount
        onCreated={(name) => {
          setDone(t("accounts.created", { name }));
          list.reload();
        }}
      />
    </section>
  );
}

function RoleSelect({ id, value, onChange }: { id: string; value: Role; onChange: (r: Role) => void }) {
  const t = useT();
  return (
    <div className="field">
      <label htmlFor={id}>{t("accounts.col.role")}</label>
      <select id={id} value={value} onChange={(e) => onChange(e.target.value as Role)}>
        {roles.map((r) => (
          <option key={r} value={r}>{t(`role.${r}`)}</option>
        ))}
      </select>
    </div>
  );
}

function AccountCard({ admin, self, onChanged, onClose }: {
  admin: Admin;
  self: boolean;
  onChanged: (self: boolean) => void;
  onClose: () => void;
}) {
  const t = useT();
  const [role, setRole] = useState<Role>(admin.role);
  const { attempt, box, error, busy } = useConfirmed();
  const change = (run: () => Promise<void>) =>
    void attempt(async () => {
      await run();
      onChanged(self);
    });
  const disabled = admin.disabled_at !== null;
  return (
    <section aria-labelledby="account-title" className="note">
      <h3 id="account-title">{t("account.title", { name: admin.username })}</h3>
      {self && <p className="note note-warn">{t("account.self")}</p>}
      <p className="muted">{t("account.ends")}</p>
      <RoleSelect id="account-role" value={role} onChange={setRole} />
      <p className="actions">
        <button type="button" disabled={busy || role === admin.role} onClick={() => change(() => api.updateAdmin(admin.id, { role }))}>
          {t("account.setRole")}
        </button>{" "}
        <button type="button" disabled={busy} onClick={() => change(() => api.updateAdmin(admin.id, { disabled: !disabled }))}>
          {disabled ? t("account.enable") : t("account.disable")}
        </button>{" "}
        <button type="button" className="link" onClick={onClose}>{t("account.close")}</button>
      </p>
      {box}
      <ErrorNote error={error} />
    </section>
  );
}

function CreateAccount({ onCreated }: { onCreated: (name: string) => void }) {
  const t = useT();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [role, setRole] = useState<Role>("read_only");
  const { attempt, box, error, busy } = useConfirmed();
  const submit = (e: FormEvent) => {
    e.preventDefault();
    const name = username.trim();
    void attempt(async () => {
      await api.createAdmin(name, password, role);
      setUsername("");
      setPassword("");
      onCreated(name);
    });
  };
  // The confirmation box has its own form, so it stays outside this one.
  return (
    <>
      <form onSubmit={submit} aria-labelledby="new-account-title" aria-busy={busy}>
        <h3 id="new-account-title">{t("accounts.new")}</h3>
        <p className="muted">{t("accounts.newHint")}</p>
        <Field id="new-account-name" label={t("accounts.name")} value={username} onChange={setUsername} autoComplete="off" />
        <Field id="new-account-password" label={t("accounts.password")} value={password} onChange={setPassword} type="password"
          autoComplete="new-password" />
        <RoleSelect id="new-account-role" value={role} onChange={setRole} />
        <ErrorNote error={error} />
        <button type="submit" disabled={busy}>{t("accounts.create")}</button>
      </form>
      {box}
    </>
  );
}
