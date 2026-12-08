// Users and rights (plan A2 step 6): read only. The technical users and
// their rights come from the bot's external panel (ADR-0018); Mimas shows
// them and the traffic usage of a right with its honest state (a confirmed
// zero is not "no reports yet").
import { useState, type FormEvent } from "react";
import { api, type Entitlement, type UsageState } from "./api";
import { Freshness } from "./dashboard";
import { useLang, useT } from "./i18n";
import { Field, formatBytes, formatTime, LoadedView, More, ScreenTitle, useLoad, usePaged } from "./ui";

export const USERS_PAGE = 100;

export function UsersScreen() {
  const t = useT();
  return (
    <>
      <ScreenTitle>{t("nav.users")}</ScreenTitle>
      <p>{t("users.source")}</p>
      <TechnicalUsers />
      <Rights />
    </>
  );
}

function TechnicalUsers() {
  const t = useT();
  const list = usePaged((after) => api.users(USERS_PAGE, after), (p) => p.users, (p) => p.next_after, []);
  return (
    <section aria-labelledby="users-title" className="block">
      <h2 id="users-title">{t("users.tech")}</h2>
      <LoadedView state={list.state}>
        {() =>
          list.items.length === 0 ? (
            <p>{t("users.empty")}</p>
          ) : (
            <>
              <table>
                <caption className="sr-only">{t("users.tech")}</caption>
                <thead>
                  <tr>
                    <th scope="col">{t("users.col.handle")}</th>
                    <th scope="col">{t("users.col.name")}</th>
                  </tr>
                </thead>
                <tbody>
                  {list.items.map((u) => (
                    <tr key={u.id}>
                      <td><code>{u.handle}</code></td>
                      <td>{u.display_name ?? <span className="muted">{t("users.noName")}</span>}</td>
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

function Rights() {
  const t = useT();
  const [name, setName] = useState("");
  const [shown, setShown] = useState<string | null>(null);
  const submit = (e: FormEvent) => {
    e.preventDefault();
    setShown(name.trim());
  };
  return (
    <section aria-labelledby="rights-title" className="block">
      <h2 id="rights-title">{t("rights.title")}</h2>
      <form onSubmit={submit} className="inline">
        <Field id="rights-integration" label={t("rights.integration")} value={name} onChange={setName} autoComplete="off" />
        <button type="submit">{t("rights.show")}</button>
      </form>
      {shown && <IntegrationRights key={shown} integration={shown} />}
    </section>
  );
}

function IntegrationRights({ integration }: { integration: string }) {
  const t = useT();
  const lang = useLang();
  const [open, setOpen] = useState<string | null>(null);
  const list = usePaged((after) => api.entitlements(integration, USERS_PAGE, after), (p) => p.entitlements,
    (p) => p.next_after, [integration]);
  return (
    <>
      <LoadedView state={list.state}>
        {() =>
          list.items.length === 0 ? (
            <p>{t("rights.empty", { name: integration })}</p>
          ) : (
            <>
              <table>
                <caption>{t("rights.table", { name: integration })}</caption>
                <thead>
                  <tr>
                    <th scope="col">{t("rights.col.external")}</th>
                    <th scope="col">{t("rights.col.user")}</th>
                    <th scope="col">{t("rights.col.effective")}</th>
                    <th scope="col">{t("rights.col.until")}</th>
                    <th scope="col">{t("rights.col.quota")}</th>
                    <th scope="col">{t("rights.col.version")}</th>
                    <th scope="col">{t("rights.col.updated")}</th>
                  </tr>
                </thead>
                <tbody>
                  {list.items.map((e: Entitlement) => (
                    <tr key={e.external_id}>
                      <td>
                        <button type="button" className="link" aria-expanded={open === e.external_id}
                          onClick={() => setOpen(open === e.external_id ? null : e.external_id)}>{e.external_id}</button>
                      </td>
                      <td><code>{e.user_handle}</code></td>
                      <td>{t(`effective.${e.effective}`)}</td>
                      <td>{e.valid_until ? formatTime(lang, e.valid_until) : t("rights.forever")}</td>
                      <td>{e.quota_bytes === null ? t("rights.noQuota") : formatBytes(lang, e.quota_bytes)}</td>
                      <td>{e.version}</td>
                      <td>{formatTime(lang, e.updated_at)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              <More shown={list.hasMore} onMore={list.more} error={list.moreError} />
            </>
          )
        }
      </LoadedView>
      {open && <UsageView key={open} integration={integration} externalId={open} />}
      <Freshness at={list.state.kind === "ready" ? list.state.at : null} onRefresh={list.reload} />
    </>
  );
}

function UsageView({ integration, externalId }: { integration: string; externalId: string }) {
  const t = useT();
  const lang = useLang();
  const { state } = useLoad(() => api.usage(integration, externalId), [integration, externalId]);
  return (
    <section aria-labelledby="usage-title" className="note">
      <h3 id="usage-title">{t("usage.title", { id: externalId })}</h3>
      <LoadedView state={state}>
        {({ usage }) => (
          <>
            <p><strong>{t(`usage.state.${usage.state as UsageState}`)}</strong></p>
            {/* With no report there is no number to show: no decorative zero. */}
            {usage.state !== "no_reports" && (
              <ul>
                <li>{t("usage.up", { n: formatBytes(lang, usage.up) })}</li>
                <li>{t("usage.down", { n: formatBytes(lang, usage.down) })}</li>
              </ul>
            )}
            {usage.last_report_at && <p>{t("usage.lastReport", { time: formatTime(lang, usage.last_report_at) })}</p>}
            {usage.stale_nodes.length > 0 && <p>{t("usage.stale", { list: usage.stale_nodes.join(", ") })}</p>}
          </>
        )}
      </LoadedView>
    </section>
  );
}
