// Settings (ТЗ §14.6 «доступы»), in parts: the caller's own account and,
// for an Administrator, the accounts and roles (step 6г-1, account.tsx);
// the audit log — read-only pages with filters (MIM-SEC-004: the UI never
// changes the log) and its export for an Administrator after a fresh TOTP
// confirmation (ADR-0025 §13); API tokens for an Administrator (step 6г-2,
// tokens.tsx).
import { useState, type FormEvent } from "react";
import { Accounts, MyAccount } from "./account";
import { api, type AuditFilter, type Role, type WhoAmI } from "./api";
import { Tokens } from "./tokens";
import { useConfirmed } from "./confirm";
import { Freshness } from "./dashboard";
import { useLang, useT, type TextKey } from "./i18n";
import { can, ErrorNote, Field, formatTime, LoadedView, More, Notice, ScreenTitle, usePaged } from "./ui";

export const AUDIT_PAGE = 100;
export const EXPORT_PAGE = 500;

// The audit's actor kinds (migration 22); an unknown kind is shown as is.
const actorKinds = new Set(["admin", "api_token", "node", "system", "anonymous", "host"]);

type Part = "account" | "accounts" | "tokens" | "audit";

export function SettingsScreen({ me, onEnded }: { me: WhoAmI; onEnded: () => void }) {
  const t = useT();
  const [part, setPart] = useState<Part>("account");
  const parts: [Part, string][] = [
    ["account", t("settings.part.account")],
    ...(can.manageAccounts(me.role) ? [["accounts", t("settings.part.accounts")] as [Part, string]] : []),
    ...(can.manageTokens(me.role) ? [["tokens", t("tokens.title")] as [Part, string]] : []),
    ["audit", t("audit.title")],
  ];
  return (
    <>
      <ScreenTitle>{t("settings.title")}</ScreenTitle>
      <nav aria-label={t("settings.parts")} className="parts">
        <ul>
          {parts.map(([key, label]) => (
            <li key={key}>
              <button type="button" className="tab" aria-current={part === key ? "page" : undefined} onClick={() => setPart(key)}>
                {label}
              </button>
            </li>
          ))}
        </ul>
      </nav>
      {part === "account" && <MyAccount />}
      {part === "accounts" && can.manageAccounts(me.role) && <Accounts me={me} onEnded={onEnded} />}
      {part === "tokens" && can.manageTokens(me.role) && <Tokens />}
      {part === "audit" && <AuditLog role={me.role} />}
    </>
  );
}

const noFilter: AuditFilter = { action: "", target_id: "" };

function AuditLog({ role }: { role: Role }) {
  const t = useT();
  const lang = useLang();
  const [action, setAction] = useState("");
  const [target, setTarget] = useState("");
  const [filter, setFilter] = useState<AuditFilter>(noFilter);
  const list = usePaged((after) => api.audit(filter, AUDIT_PAGE, after), (p) => p.events, (p) => p.next_after,
    [filter.action, filter.target_id]);
  const apply = (e: FormEvent) => {
    e.preventDefault();
    setFilter({ action: action.trim(), target_id: target.trim() });
  };
  const filtered = filter.action !== "" || filter.target_id !== "";
  const actor = (kind: string) => (actorKinds.has(kind) ? t(`actor.${kind}` as TextKey) : kind);
  return (
    <section aria-labelledby="audit-title" className="block">
      <h2 id="audit-title">{t("audit.title")}</h2>
      <p>{t("audit.intro")}</p>
      <form onSubmit={apply} className="inline">
        <Field id="audit-action" label={t("audit.action")} value={action} onChange={setAction} autoComplete="off" required={false} />
        <Field id="audit-target" label={t("audit.target")} value={target} onChange={setTarget} autoComplete="off" required={false} />
        <button type="submit">{t("audit.apply")}</button>
      </form>
      <Export role={role} filter={filter} />
      <LoadedView state={list.state}>
        {() =>
          list.items.length === 0 ? (
            <p>{filtered ? t("audit.emptyFiltered") : t("audit.empty")}</p>
          ) : (
            <>
              <table>
                <caption className="sr-only">{t("audit.title")}</caption>
                <thead>
                  <tr>
                    <th scope="col">{t("audit.col.id")}</th>
                    <th scope="col">{t("audit.col.time")}</th>
                    <th scope="col">{t("audit.col.actor")}</th>
                    <th scope="col">{t("audit.col.action")}</th>
                    <th scope="col">{t("audit.col.target")}</th>
                    <th scope="col">{t("audit.col.outcome")}</th>
                    <th scope="col">{t("audit.col.details")}</th>
                  </tr>
                </thead>
                <tbody>
                  {list.items.map((e) => (
                    <tr key={e.id}>
                      <td>{e.id}</td>
                      <td>{formatTime(lang, e.occurred_at)}</td>
                      <td>
                        {actor(e.actor.kind)}
                        {e.actor.id && <> <code className="id">{e.actor.id}</code></>}
                      </td>
                      <td><code>{e.action}</code></td>
                      <td>{e.target_kind && <code className="id">{`${e.target_kind} ${e.target_id ?? ""}`}</code>}</td>
                      <td>{e.outcome}</td>
                      <td>
                        <details>
                          <summary>{t("audit.details")}</summary>
                          <pre>{JSON.stringify(e.details, null, 2)}</pre>
                        </details>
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
    </section>
  );
}

/** downloadAudit reads every export page under one boundary and saves them as one file. */
async function downloadAudit(filter: AuditFilter): Promise<number> {
  const parts: string[] = [];
  let after: string | null = null;
  let through: string | null = null;
  for (;;) {
    const q = new URLSearchParams({ limit: String(EXPORT_PAGE) });
    if (after) {
      q.set("after", after);
    }
    if (through) {
      q.set("through", through);
    }
    for (const [name, value] of Object.entries(filter)) {
      if (value) {
        q.set(name, value);
      }
    }
    const page = await api.exportPage(q);
    parts.push(page.text);
    // The first page fixes the boundary: later records stay out (ADR-0025 §13).
    through ??= page.through;
    if (!page.nextAfter) {
      break;
    }
    after = page.nextAfter;
  }
  const text = parts.join("");
  const url = URL.createObjectURL(new Blob([text], { type: "application/x-ndjson" }));
  const link = document.createElement("a");
  link.href = url;
  link.download = "mimas-audit.ndjson";
  document.body.appendChild(link);
  link.click();
  link.remove();
  // Revoked later: some browsers cancel a download whose URL is revoked at once.
  window.setTimeout(() => URL.revokeObjectURL(url), 60_000);
  return text.split("\n").filter((line) => line !== "").length;
}

function Export({ role, filter }: { role: Role; filter: AuditFilter }) {
  const t = useT();
  const [done, setDone] = useState<number | null>(null);
  const { attempt, box, error, busy } = useConfirmed();
  if (!can.exportAudit(role)) {
    return <p className="muted">{t("export.adminOnly")}</p>;
  }
  const start = () => {
    setDone(null);
    void attempt(async () => setDone(await downloadAudit(filter)));
  };
  return (
    <div className="export">
      <p className="muted">{t("export.hint")}</p>
      <button type="button" onClick={start} disabled={busy}>{t("export.button")}</button>
      {box}
      <ErrorOrDone error={error} done={done} />
    </div>
  );
}

function ErrorOrDone({ error, done }: { error: unknown; done: number | null }) {
  const t = useT();
  if (error) {
    return <ErrorNote error={error} />;
  }
  return done === null ? null : <Notice>{t("export.done", { n: done })}</Notice>;
}
