// The signed-in frame: the menu in the order of ТЗ §14.1 with only the
// sections that exist (no "coming soon", §14.5), who is signed in, and the
// open section. The Dashboard opens first.
import { useState } from "react";
import { type Node, type WhoAmI } from "./api";
import { DashboardScreen } from "./dashboard";
import { useT } from "./i18n";
import { NodeCard, NodesScreen } from "./nodes";

type View = { page: "dashboard" } | { page: "nodes"; focusNew: boolean } | { page: "node"; node: Node };

export function Shell({ me, onLogout }: { me: WhoAmI; onLogout: () => void }) {
  const t = useT();
  const [view, setView] = useState<View>({ page: "dashboard" });
  const section = view.page === "dashboard" ? "dashboard" : "nodes";
  const item = (key: "dashboard" | "nodes", label: string, open: () => void) => (
    <li>
      <button type="button" className="tab" aria-current={section === key ? "page" : undefined} onClick={open}>{label}</button>
    </li>
  );
  return (
    <div className="shell">
      <div className="bar">
        <nav aria-label={t("nav.label")}>
          <ul>
            {item("dashboard", t("nav.dashboard"), () => setView({ page: "dashboard" }))}
            {item("nodes", t("nav.nodes"), () => setView({ page: "nodes", focusNew: false }))}
          </ul>
        </nav>
        <div className="who">
          <span className="sr-only">{t("shell.signedIn")}</span>
          <span>{me.username}</span>
          <span className="muted">{t(`role.${me.role}`)}</span>
          <button type="button" className="link" onClick={onLogout}>{t("shell.logout")}</button>
        </div>
      </div>
      <section aria-labelledby="screen-title" key={view.page === "node" ? view.node.id : view.page}>
        {view.page === "dashboard" && (
          <DashboardScreen
            role={me.role}
            onAddNode={() => setView({ page: "nodes", focusNew: true })}
            onOpenNodes={() => setView({ page: "nodes", focusNew: false })}
          />
        )}
        {view.page === "nodes" && (
          <NodesScreen role={me.role} focusNew={view.focusNew} onOpen={(node) => setView({ page: "node", node })} />
        )}
        {view.page === "node" && (
          <NodeCard node={view.node} role={me.role} onBack={() => setView({ page: "nodes", focusNew: false })} />
        )}
      </section>
    </div>
  );
}
