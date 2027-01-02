// Nodes (plan A2 step 6): the list by pages, a new node, and a node's card
// with its state and where it comes from, its certificate, the Access State
// version the node confirmed and its command queue. The enrollment token is
// shown once and forgotten when the card closes.
import { useEffect, useRef, useState, type FormEvent } from "react";
import { api, type Node, type Role } from "./api";
import { Freshness } from "./dashboard";
import { useLang, useT } from "./i18n";
import { nodeState } from "./nodeState";
import { NodeEvidence, type Recovery } from "./recovery";
import { can, ErrorNote, formatTime, LoadedView, Notice, ScreenTitle, useLoad } from "./ui";

export const LIST_PAGE = 100;

export function NodesScreen({ role, focusNew, onOpen }: { role: Role; focusNew: boolean; onOpen: (n: Node) => void }) {
  const t = useT();
  const lang = useLang();
  const [nodes, setNodes] = useState<Node[]>([]);
  const [next, setNext] = useState<string | null>(null);
  const [ca, setCa] = useState("");
  const [moreError, setMoreError] = useState<unknown>(null);
  const [moreBusy, setMoreBusy] = useState(false);
  // Refresh starts a new list generation. Late pages and errors belong only
  // to the generation that requested them, never to the refreshed list.
  const generation = useRef(0);
  const ready = useRef(false);
  const pendingMore = useRef<object | null>(null);
  const invalidate = () => {
    generation.current++;
    ready.current = false;
    pendingMore.current = null;
  };
  useEffect(() => () => invalidate(), []);
  const { state, reload: readFirst } = useLoad(async () => {
    const current = ++generation.current;
    ready.current = false;
    pendingMore.current = null;
    setMoreBusy(false);
    setMoreError(null);
    const page = await api.nodes(LIST_PAGE, null);
    if (current === generation.current) {
      setNodes(page.nodes);
      setNext(page.next_after);
      setCa(page.ca_fingerprint);
      ready.current = true;
    }
    return page;
  }, []);
  const reload = () => {
    // Invalidate synchronously, before useLoad's next effect can begin.
    invalidate();
    setMoreBusy(false);
    setMoreError(null);
    readFirst();
  };
  const more = async () => {
    if (!ready.current || pendingMore.current || next === null) return;
    const current = generation.current;
    const request = {};
    pendingMore.current = request;
    setMoreBusy(true);
    setMoreError(null);
    try {
      const page = await api.nodes(LIST_PAGE, next);
      if (current === generation.current) {
        setNodes((list) => [...list, ...page.nodes]);
        setNext(page.next_after);
      }
    } catch (err) {
      if (current === generation.current) setMoreError(err);
    } finally {
      if (pendingMore.current === request) {
        pendingMore.current = null;
        setMoreBusy(false);
      }
    }
  };
  return (
    <>
      <ScreenTitle>{t("nav.nodes")}</ScreenTitle>
      {can.writeNodes(role) ? <NewNode focus={focusNew} onCreated={onOpen} /> : <p className="muted">{t("nodes.writersOnly")}</p>}
      <LoadedView state={state}>
        {() =>
          nodes.length === 0 ? (
            <p>{t("nodes.empty")}</p>
          ) : (
            <>
              <table>
                <caption>{t("nav.nodes")}</caption>
                <thead>
                  <tr>
                    <th scope="col">{t("nodes.col.name")}</th>
                    <th scope="col">{t("nodes.col.state")}</th>
                    <th scope="col">{t("nodes.col.lastSeen")}</th>
                    <th scope="col">{t("nodes.col.agent")}</th>
                  </tr>
                </thead>
                <tbody>
                  {nodes.map((n) => (
                    <tr key={n.id}>
                      <td>
                        <button type="button" className="link" onClick={() => onOpen(n)}>{n.name}</button>
                      </td>
                      <td>{t(`state.${nodeState(n)}`)}</td>
                      <td>{n.last_seen_at ? formatTime(lang, n.last_seen_at) : t("nodes.never")}</td>
                      <td>{n.agent_version || t("nodes.noVersion")}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              <ErrorNote error={moreError} />
              {next && <button type="button" onClick={more} disabled={moreBusy}>{t("nodes.more")}</button>}
              {ca && (
                <p className="muted">
                  {t("nodes.ca")}: <code>{ca}</code>
                </p>
              )}
            </>
          )
        }
      </LoadedView>
      <Freshness at={state.kind === "ready" ? state.at : null} onRefresh={reload} />
    </>
  );
}

function NewNode({ focus, onCreated }: { focus: boolean; onCreated: (n: Node) => void }) {
  const t = useT();
  const [name, setName] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const input = useRef<HTMLInputElement>(null);
  // Runs after the heading took the focus: "Add a node" leads to the field.
  useEffect(() => {
    if (focus) {
      input.current?.focus();
    }
  }, [focus]);
  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      onCreated(await api.createNode(name.trim()));
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  };
  return (
    <form onSubmit={submit} aria-busy={busy} className="inline">
      <div className="field">
        <label htmlFor="new-node-name">{t("nodes.newName")}</label>
        <input id="new-node-name" ref={input} value={name} onChange={(e) => setName(e.target.value)} required
          autoComplete="off" spellCheck={false} />
      </div>
      <ErrorNote error={error} />
      <button type="submit" disabled={busy}>{t("nodes.create")}</button>
    </form>
  );
}

export function NodeCard({ node, role, recovery, onBack }: { node: Node; role: Role; recovery: Recovery; onBack: () => void }) {
  const t = useT();
  const lang = useLang();
  const cert = node.certificate;
  return (
    <>
      <p>
        <button type="button" className="link" onClick={onBack}>{t("card.back")}</button>
      </p>
      <ScreenTitle>{node.name}</ScreenTitle>
      <dl className="facts">
        <dt>{t("card.state")}</dt>
        <dd>
          <strong>{t(`state.${nodeState(node)}`)}</strong>
          <span className="muted"> {t("card.source")}</span>
        </dd>
        <dt>{t("card.lastSeen")}</dt>
        <dd>{node.last_seen_at ? formatTime(lang, node.last_seen_at) : t("nodes.never")}</dd>
        <dt>{t("card.agent")}</dt>
        <dd>{node.agent_version || t("nodes.noVersion")}</dd>
        <dt>{t("card.protocol")}</dt>
        <dd>{node.protocol_version || t("nodes.noVersion")}</dd>
        <dt>{t("card.certificate")}</dt>
        <dd>
          {cert ? (
            <>
              <code>{cert.serial}</code> {t("card.certValid", { time: formatTime(lang, cert.not_after) })}
            </>
          ) : (
            t("card.noCertificate")
          )}
        </dd>
        <dt>{t("card.created")}</dt>
        <dd>{formatTime(lang, node.created_at)}</dd>
      </dl>
      {can.writeNodes(role) && <Enrollment nodeId={node.id} />}
      <NodeEvidence nodeId={node.id} role={role} recovery={recovery} />
      <AccessState nodeId={node.id} />
      <Queue nodeId={node.id} />
    </>
  );
}

function Enrollment({ nodeId }: { nodeId: string }) {
  const t = useT();
  const lang = useLang();
  const [expiry, setExpiry] = useState("1h");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [issued, setIssued] = useState<{ token: string; expires_at: string; ca: string } | null>(null);
  const [copied, setCopied] = useState(false);
  const issue = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    setCopied(false);
    try {
      const r = await api.enrollmentToken(nodeId, expiry);
      setIssued({ token: r.token, expires_at: r.expires_at, ca: r.ca_fingerprint });
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  };
  const copy = async () => {
    if (issued && navigator.clipboard) {
      await navigator.clipboard.writeText(issued.token);
      setCopied(true);
    }
  };
  return (
    <section aria-labelledby="token-title" className="block">
      <h2 id="token-title">{t("token.title")}</h2>
      <form onSubmit={issue} aria-busy={busy} className="inline">
        <div className="field">
          <label htmlFor="token-expiry">{t("token.expiry")}</label>
          <select id="token-expiry" value={expiry} onChange={(e) => setExpiry(e.target.value)}>
            <option value="15m">{t("token.15m")}</option>
            <option value="1h">{t("token.1h")}</option>
            <option value="24h">{t("token.24h")}</option>
          </select>
        </div>
        <button type="submit" disabled={busy}>{t("token.issue")}</button>
      </form>
      <ErrorNote error={error} />
      {issued && (
        <div className="note">
          <p>
            <code className="secret">{issued.token}</code>
          </p>
          <p>{t("token.once", { time: formatTime(lang, issued.expires_at) })}</p>
          <p>
            {t("nodes.ca")}: <code>{issued.ca}</code>
          </p>
          <button type="button" onClick={copy}>{t("token.copy")}</button>
          {copied && <Notice>{t("token.copied")}</Notice>}
        </div>
      )}
    </section>
  );
}

function AccessState({ nodeId }: { nodeId: string }) {
  const t = useT();
  const lang = useLang();
  const { state, reload } = useLoad(() => api.access(nodeId), [nodeId]);
  return (
    <section aria-labelledby="access-title" className="block">
      <h2 id="access-title">{t("access.title")}</h2>
      <LoadedView state={state}>
        {(page) =>
          page.instances.length === 0 ? (
            <p>{t("access.empty")}</p>
          ) : (
            <table>
              <caption className="sr-only">{t("access.title")}</caption>
              <thead>
                <tr>
                  <th scope="col">{t("access.col.instance")}</th>
                  <th scope="col">{t("access.col.version")}</th>
                  <th scope="col">{t("access.col.applied")}</th>
                  <th scope="col">{t("access.col.sync")}</th>
                </tr>
              </thead>
              <tbody>
                {page.instances.map((i) => (
                  <tr key={i.engine_instance}>
                    <td>{i.engine_instance}</td>
                    <td>{i.seq}</td>
                    <td>
                      {i.applied_at ? `${i.applied_seq} — ${formatTime(lang, i.applied_at)}` : t("access.notYet")}
                    </td>
                    <td>{i.in_sync ? t("access.inSync") : t("access.behind")}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )
        }
      </LoadedView>
      <Freshness at={state.kind === "ready" ? state.at : null} onRefresh={reload} />
    </section>
  );
}

function Queue({ nodeId }: { nodeId: string }) {
  const t = useT();
  const lang = useLang();
  const { state, reload } = useLoad(() => api.commands(nodeId), [nodeId]);
  return (
    <section aria-labelledby="queue-title" className="block">
      <h2 id="queue-title">{t("queue.title")}</h2>
      <LoadedView state={state}>
        {(page) =>
          page.commands.length === 0 ? (
            <p>{t("queue.empty")}</p>
          ) : (
            <>
              <table>
                <caption className="sr-only">{t("queue.title")}</caption>
                <thead>
                  <tr>
                    <th scope="col">{t("queue.col.seq")}</th>
                    <th scope="col">{t("queue.col.kind")}</th>
                    <th scope="col">{t("queue.col.state")}</th>
                    <th scope="col">{t("queue.col.created")}</th>
                    <th scope="col">{t("queue.col.deadline")}</th>
                    <th scope="col">{t("queue.col.reason")}</th>
                  </tr>
                </thead>
                <tbody>
                  {page.commands.map((c) => (
                    <tr key={c.id}>
                      <td>{c.seq}</td>
                      <td><code>{c.kind}</code></td>
                      <td>{t(`cmd.${c.state}`)}</td>
                      <td>{formatTime(lang, c.created_at)}</td>
                      <td>{formatTime(lang, c.deadline)}</td>
                      <td>{c.reason || c.blocked_reason}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              {page.next_after && <p>{t("queue.first", { n: page.commands.length })}</p>}
            </>
          )
        }
      </LoadedView>
      <Freshness at={state.kind === "ready" ? state.at : null} onRefresh={reload} />
    </section>
  );
}
