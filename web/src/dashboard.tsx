// The Dashboard (ТЗ §14.2): only the panel's real data. "Needs attention"
// is the panel's catalog (ADR-0026 п. 9); nodes are counted by state in
// words. Nothing is invented: no data is an honest empty state with the next
// step, and a failure is shown as a failure.
import { useState } from "react";
import { api, type Alert, type Node, type Role } from "./api";
import { useLang, useT } from "./i18n";
import { nodeState, nodeStates, type NodeState } from "./nodeState";
import { can, ErrorNote, formatTime, LoadedView, ScreenTitle, useLoad } from "./ui";

// The Dashboard counts every node, page by page, up to this many.
export const COUNT_PAGE = 500;
const COUNT_PAGES = 20;

async function allNodes(): Promise<{ nodes: Node[]; truncated: boolean }> {
  const nodes: Node[] = [];
  let after: string | null = null;
  for (let i = 0; i < COUNT_PAGES; i++) {
    const page = await api.nodes(COUNT_PAGE, after);
    nodes.push(...page.nodes);
    if (!page.next_after) {
      return { nodes, truncated: false };
    }
    after = page.next_after;
  }
  return { nodes, truncated: true };
}

export function DashboardScreen({ role, alertRevision, onAddNode, onOpenNodes }: {
  role: Role;
  alertRevision: number;
  onAddNode: () => void;
  onOpenNodes: () => void;
}) {
  const t = useT();
  return (
    <>
      <ScreenTitle>{t("nav.dashboard")}</ScreenTitle>
      <Attention key={alertRevision} role={role} />
      <NodeSummary role={role} onAddNode={onAddNode} onOpenNodes={onOpenNodes} />
    </>
  );
}

function Attention({ role }: { role: Role }) {
  const t = useT();
  const { state, reload } = useLoad(() => api.alerts(), []);
  return (
    <section aria-labelledby="attention-title" className="block">
      <h2 id="attention-title">{t("attention.title")}</h2>
      <LoadedView state={state}>
        {(page) =>
          page.alerts.length === 0 ? (
            <p>{t("attention.empty")}</p>
          ) : (
            <>
              <ul className="alerts">
                {page.alerts.map((a) => (
                  <AlertItem key={a.id} alert={a} role={role} onDone={reload} />
                ))}
              </ul>
              {page.next_after && <p>{t("attention.more")}</p>}
            </>
          )
        }
      </LoadedView>
      <Freshness at={state.kind === "ready" ? state.at : null} onRefresh={reload} />
    </section>
  );
}

function AlertItem({ alert, role, onDone }: { alert: Alert; role: Role; onDone: () => void }) {
  const t = useT();
  const lang = useLang();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const acknowledge = async () => {
    setBusy(true);
    setError(null);
    try {
      await api.acknowledgeAlert(alert.id, alert.occurrences);
      onDone();
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  };
  return (
    <li className={`alert alert-${alert.severity}`}>
      <p>
        <strong className="badge">{t(`severity.${alert.severity}`)}</strong> {alert.text[lang]}
      </p>
      <p>{alert.next[lang]}</p>
      <p className="muted">{t("attention.repeated", { n: alert.occurrences, time: formatTime(lang, alert.last_seen_at) })}</p>
      <ErrorNote error={error} />
      {can.acknowledgeAlerts(role) && (
        <button type="button" onClick={acknowledge} disabled={busy}>{t("attention.ack")}</button>
      )}
    </li>
  );
}

function NodeSummary({ role, onAddNode, onOpenNodes }: { role: Role; onAddNode: () => void; onOpenNodes: () => void }) {
  const t = useT();
  const { state, reload } = useLoad(allNodes, []);
  return (
    <section aria-labelledby="summary-title" className="block">
      <h2 id="summary-title">{t("dash.nodes")}</h2>
      <LoadedView state={state}>
        {({ nodes, truncated }) => {
          if (nodes.length === 0) {
            return (
              <>
                <p>{t("dash.noNodes")}</p>
                <p>{t("dash.noNodesNext")}</p>
                <AddNode role={role} onAddNode={onAddNode} />
              </>
            );
          }
          const counts = new Map<NodeState, number>();
          for (const n of nodes) {
            const s = nodeState(n);
            counts.set(s, (counts.get(s) ?? 0) + 1);
          }
          return (
            <>
              <ul className="counts">
                <li>{t("dash.total", { n: nodes.length })}</li>
                {nodeStates.filter((s) => counts.has(s)).map((s) => (
                  <li key={s}>{t(`dash.count.${s}`, { n: counts.get(s)! })}</li>
                ))}
              </ul>
              {truncated && <p>{t("dash.truncated", { n: nodes.length })}</p>}
              <p>
                <button type="button" className="link" onClick={onOpenNodes}>{t("dash.openNodes")}</button>
              </p>
              <AddNode role={role} onAddNode={onAddNode} />
            </>
          );
        }}
      </LoadedView>
      <Freshness at={state.kind === "ready" ? state.at : null} onRefresh={reload} />
    </section>
  );
}

function AddNode({ role, onAddNode }: { role: Role; onAddNode: () => void }) {
  const t = useT();
  if (!can.writeNodes(role)) {
    return <p className="muted">{t("nodes.writersOnly")}</p>;
  }
  return <button type="button" className="big" onClick={onAddNode}>{t("dash.addNode")}</button>;
}

/** Freshness: when the shown data was read, and a way to read it again. */
export function Freshness({ at, onRefresh }: { at: Date | null; onRefresh: () => void }) {
  const t = useT();
  const lang = useLang();
  return (
    <p className="muted fresh">
      {at && <span>{t("data.asOf", { time: formatTime(lang, at.toISOString()) })} </span>}
      <button type="button" className="link" onClick={onRefresh}>{t("data.refresh")}</button>
    </p>
  );
}
