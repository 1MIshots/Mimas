// Settings, step 6г-2: API tokens for the external bot panel and other
// programs (ADR-0017, ADR-0018), only for an Administrator. A token gets
// only the chosen scopes; one with rights scopes names its integration.
// The secret is shown once and dropped when the user says it is saved;
// issuing and revoking are confirmed with TOTP (useConfirmed), and revoking
// asks first: a program loses its access at once.
import { useState, type FormEvent } from "react";
import { api, type ApiToken, type Scope } from "./api";
import { useConfirmed } from "./confirm";
import { Freshness } from "./dashboard";
import { useLang, useT } from "./i18n";
import { ErrorNote, Field, FocusedHeading, formatTime, LoadedView, More, Notice, UiError, usePaged } from "./ui";

export const TOKENS_PAGE = 100;
const scopes: Scope[] = ["users:read", "entitlements:read", "entitlements:write"];
const rightsScope = (s: Scope) => s !== "users:read";
/** Lifetimes offered; the panel allows at most 366 days. */
const lifetimes = ["720h", "2160h", "4320h", "8760h"] as const;

export function Tokens() {
  const t = useT();
  const lang = useLang();
  const list = usePaged((after) => api.tokens(TOKENS_PAGE, after), (p) => p.api_tokens, (p) => p.next_after, []);
  const [asking, setAsking] = useState<ApiToken | null>(null);
  const [done, setDone] = useState<string | null>(null);
  const revoke = useConfirmed();
  const state = (k: ApiToken) => {
    if (k.revoked_at) {
      return t("tokens.revoked", { at: formatTime(lang, k.revoked_at) });
    }
    return new Date(k.expires_at).getTime() <= Date.now() ? t("tokens.expired") : t("tokens.active");
  };
  const live = (k: ApiToken) => !k.revoked_at && new Date(k.expires_at).getTime() > Date.now();
  const confirmRevoke = (k: ApiToken) => {
    setAsking(null);
    setDone(null);
    void revoke.attempt(async () => {
      await api.revokeToken(k.id);
      setDone(t("tokens.revokedDone", { name: k.name }));
      list.reload();
    });
  };
  return (
    <section aria-labelledby="tokens-title" className="block">
      <h2 id="tokens-title">{t("tokens.title")}</h2>
      <p>{t("tokens.intro")}</p>
      {done && <Notice>{done}</Notice>}
      <LoadedView state={list.state}>
        {() =>
          list.items.length === 0 ? (
            <p>{t("tokens.empty")}</p>
          ) : (
            <>
              <table>
                <caption className="sr-only">{t("tokens.title")}</caption>
                <thead>
                  <tr>
                    <th scope="col">{t("tokens.col.name")}</th>
                    <th scope="col">{t("tokens.col.integration")}</th>
                    <th scope="col">{t("tokens.col.scopes")}</th>
                    <th scope="col">{t("tokens.col.created")}</th>
                    <th scope="col">{t("tokens.col.expires")}</th>
                    <th scope="col">{t("tokens.col.used")}</th>
                    <th scope="col">{t("tokens.col.state")}</th>
                    <th scope="col">{t("tokens.col.actions")}</th>
                  </tr>
                </thead>
                <tbody>
                  {list.items.map((k) => (
                    <tr key={k.id}>
                      <td>{k.name}</td>
                      <td>{k.integration ? <code>{k.integration}</code> : t("tokens.noIntegration")}</td>
                      <td>{k.scopes.map((s) => (scopes.includes(s as Scope) ? t(`scope.${s as Scope}`) : s)).join(", ")}</td>
                      <td>{formatTime(lang, k.created_at)}</td>
                      <td>{formatTime(lang, k.expires_at)}</td>
                      <td>{k.last_used_at ? formatTime(lang, k.last_used_at) : t("tokens.unused")}</td>
                      <td>{state(k)}</td>
                      <td>
                        {live(k) && (
                          <button type="button" aria-label={t("tokens.revokeOne", { name: k.name })} onClick={() => setAsking(k)}
                            disabled={revoke.busy}>
                            {t("tokens.revoke")}
                          </button>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
              <More shown={list.hasMore} onMore={list.more} error={list.moreError} />
            </>
          )
        }
      </LoadedView>
      <Freshness at={list.state.kind === "ready" ? list.state.at : null} onRefresh={list.reload} />
      {asking && (
        <section aria-labelledby="revoke-title" className="note note-warn">
          <FocusedHeading key={asking.id} id="revoke-title">{t("tokens.ask", { name: asking.name })}</FocusedHeading>
          <p>{t("tokens.askWhy")}</p>
          <p className="actions">
            <button type="button" onClick={() => confirmRevoke(asking)}>{t("tokens.yes")}</button>{" "}
            <button type="button" className="link" onClick={() => setAsking(null)}>{t("confirm.cancel")}</button>
          </p>
        </section>
      )}
      {revoke.box}
      <ErrorNote error={revoke.error} />
      <NewToken onIssued={() => list.reload()} />
    </section>
  );
}

type Issued = { name: string; token: string; expires_at: string };

function NewToken({ onIssued }: { onIssued: () => void }) {
  const t = useT();
  const lang = useLang();
  const [name, setName] = useState("");
  const [chosen, setChosen] = useState<Scope[]>([]);
  const [integration, setIntegration] = useState("");
  const [lifetime, setLifetime] = useState<string>("2160h");
  const [issued, setIssued] = useState<Issued | null>(null);
  const [copied, setCopied] = useState(false);
  const [formError, setFormError] = useState<unknown>(null);
  const { attempt, box, error, busy } = useConfirmed();
  const toggle = (s: Scope) => setChosen((list) => (list.includes(s) ? list.filter((x) => x !== s) : [...list, s]));
  const submit = (e: FormEvent) => {
    e.preventDefault();
    setFormError(null);
    const label = name.trim();
    const bot = integration.trim();
    // The panel's order of scopes, whatever the order of the clicks.
    const wanted = scopes.filter((s) => chosen.includes(s));
    if (wanted.length === 0) {
      setFormError(new UiError(t("tokens.needScope")));
      return;
    }
    if (wanted.some(rightsScope) && bot === "") {
      setFormError(new UiError(t("tokens.needIntegration")));
      return;
    }
    void attempt(async () => {
      const r = await api.createToken({ name: label, scopes: wanted, expires_in: lifetime, ...(bot ? { integration: bot } : {}) });
      setIssued({ name: r.name, token: r.token, expires_at: r.expires_at });
      setCopied(false);
      setName("");
      setChosen([]);
      setIntegration("");
      onIssued();
    });
  };
  const copy = async () => {
    if (issued && navigator.clipboard) {
      await navigator.clipboard.writeText(issued.token);
      setCopied(true);
    }
  };
  return (
    <>
      {issued && (
        <section aria-labelledby="issued-title" className="note">
          <FocusedHeading key={issued.token} id="issued-title">{t("tokens.issuedTitle", { name: issued.name })}</FocusedHeading>
          <p>
            <code className="secret">{issued.token}</code>
          </p>
          <p>{t("tokens.once", { time: formatTime(lang, issued.expires_at) })}</p>
          <p className="actions">
            <button type="button" onClick={copy}>{t("token.copy")}</button>{" "}
            <button type="button" onClick={() => setIssued(null)}>{t("tokens.saved")}</button>
          </p>
          {copied && <Notice>{t("token.copied")}</Notice>}
        </section>
      )}
      <form onSubmit={submit} aria-labelledby="new-token-title" aria-busy={busy}>
        <h3 id="new-token-title">{t("tokens.new")}</h3>
        <Field id="new-token-name" label={t("tokens.name")} value={name} onChange={setName} autoComplete="off" />
        <fieldset>
          <legend>{t("tokens.scopes")}</legend>
          {scopes.map((s) => (
            <div key={s} className="check">
              <input id={`scope-${s}`} type="checkbox" checked={chosen.includes(s)} onChange={() => toggle(s)} />
              <label htmlFor={`scope-${s}`}>{`${t(`scope.${s}`)} (${s})`}</label>
            </div>
          ))}
        </fieldset>
        <Field id="new-token-integration" label={t("tokens.integration")} value={integration} onChange={setIntegration}
          autoComplete="off" required={false} />
        <div className="field">
          <label htmlFor="new-token-lifetime">{t("tokens.lifetime")}</label>
          <select id="new-token-lifetime" value={lifetime} onChange={(e) => setLifetime(e.target.value)}>
            {lifetimes.map((l) => (
              <option key={l} value={l}>{t(`tokens.life.${l}`)}</option>
            ))}
          </select>
        </div>
        <ErrorNote error={formError ?? error} />
        <button type="submit" disabled={busy}>{t("tokens.issue")}</button>
      </form>
      {box}
    </>
  );
}
