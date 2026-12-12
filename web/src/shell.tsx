// The signed-in frame: the menu in the order of ТЗ §14.1 with only the
// sections that exist (no "coming soon", §14.5), who is signed in, and the
// open section. The Dashboard opens first.
import { useState } from "react";
import { type Node, type WhoAmI } from "./api";
import { DashboardScreen } from "./dashboard";
import { useT } from "./i18n";
import { NodeCard, NodesScreen } from "./nodes";
import { RecoveryBanner, useRecovery } from "./recovery";
import { SettingsScreen } from "./settings";
import { UsersScreen } from "./users";

type View =
  | { page: "dashboard" }
  | { page: "users" }
  | { page: "nodes"; focusNew: boolean }
  | { page: "node"; node: Node }
  | { page: "settings" };
type Section = "dashboard" | "users" | "nodes" | "settings";

/** onEnded: the panel ended this session (the caller changed their own account). */
export function Shell({ me, onLogout, onEnded }: { me: WhoAmI; onLogout: () => void; onEnded: () => void }) {
  const t = useT();
  const [view, setView] = useState<View>({ page: "dashboard" });
  const recovery = useRecovery(view.page === "node" ? view.node.id : null);
  const section: Section = view.page === "node" ? "nodes" : view.page;
  const item = (key: Section, label: string, open: View) => (
    <li>
      <button type="button" className="tab" aria-current={section === key ? "page" : undefined} onClick={() => setView(open)}>
        {label}
      </button>
    </li>
  );
  return (
    <div className="shell">
      <div className="bar">
        <nav aria-label={t("nav.label")}>
          <ul>
            {item("dashboard", t("nav.dashboard"), { page: "dashboard" })}
            {item("users", t("nav.users"), { page: "users" })}
            {item("nodes", t("nav.nodes"), { page: "nodes", focusNew: false })}
            {item("settings", t("nav.settings"), { page: "settings" })}
          </ul>
        </nav>
        <div className="who">
          <span className="sr-only">{t("shell.signedIn")}</span>
          <span>{me.username}</span>
          <span className="muted">{t(`role.${me.role}`)}</span>
          <button type="button" className="link" onClick={onLogout}>{t("shell.logout")}</button>
        </div>
      </div>
      <RecoveryBanner role={me.role} recovery={recovery} />
      <section aria-labelledby="screen-title" key={view.page === "node" ? view.node.id : view.page}>
        {view.page === "dashboard" && (
          <DashboardScreen
            alertRevision={recovery.alertRevision}
            role={me.role}
            onAddNode={() => setView({ page: "nodes", focusNew: true })}
            onOpenNodes={() => setView({ page: "nodes", focusNew: false })}
          />
        )}
        {view.page === "users" && <UsersScreen />}
        {view.page === "nodes" && (
          <NodesScreen role={me.role} focusNew={view.focusNew} onOpen={(node) => setView({ page: "node", node })} />
        )}
        {view.page === "node" && (
          <NodeCard node={view.node} role={me.role} recovery={recovery} onBack={() => setView({ page: "nodes", focusNew: false })} />
        )}
        {view.page === "settings" && <SettingsScreen me={me} onEnded={onEnded} />}
      </section>
    </div>
  );
}
