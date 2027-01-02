// Independent ordinary read-only pagination regressions. All data is synthetic.
import { StrictMode } from "react";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "./App";
import { api, setCsrf, type Node, type NodePage } from "./api";
import { fakePanel, nodesPanel, signIn } from "./fakePanel";
import { LangContext } from "./i18n";
import { NodesScreen } from "./nodes";

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
function node(name: string): Node {
  return { id: name, name, created_at: "2026-12-01T00:00:00Z", online: false,
    last_seen_at: null, agent_version: "", protocol_version: 0, certificate: null };
}
function page(names: string[], next: string | null = null, ca = "synthetic-ca"): NodePage {
  return { nodes: names.map(node), next_after: next, ca_fingerprint: ca };
}
function renderList() {
  return render(<LangContext.Provider value="ru"><NodesScreen role="read_only" focusNew={false} onOpen={() => {}} /></LangContext.Provider>);
}
const moreButton = () => screen.getByRole("button", { name: "Показать ещё" });
const refresh = () => fireEvent.click(screen.getByRole("button", { name: "Обновить" }));
const names = () => within(screen.getByRole("table", { name: "Ноды" })).getAllByRole("row").slice(1)
  .map(row => within(row).getAllByRole("cell")[0].textContent);

beforeEach(() => {
  window.localStorage.clear(); window.localStorage.setItem("mimas.lang", "ru"); setCsrf(null);
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

describe("independent node list pagination", () => {
  it("App -> Nodes coalesces repeated More clicks until the first response settles", async () => {
    const pending = deferred<NodePage>();
    const calls: (string | null)[] = [];
    fakePanel(nodesPanel("read_only", { "GET /api/v1/alerts": [{ status: 200, body: { alerts: [], next_after: null } }] }));
    vi.spyOn(api, "nodes").mockImplementation(async (limit, after) => {
      if (limit === 500) return page([]);
      calls.push(after);
      return after === null ? page(["first"], "cursor-1") : pending.promise;
    });
    render(<App />); await signIn();
    const menu = await screen.findByRole("navigation", { name: "Разделы" });
    fireEvent.click(within(menu).getByRole("button", { name: "Ноды" }));
    await screen.findByRole("button", { name: "first" });
    const button = moreButton();
    act(() => { fireEvent.click(button); fireEvent.click(button); });
    expect(calls).toEqual([null, "cursor-1"]);
    expect((button as HTMLButtonElement).disabled).toBe(true);
    await act(async () => pending.resolve(page(["second"])));
    expect(names()).toEqual(["first", "second"]);
  });

  it("late More success cannot append old rows or replace the refreshed cursor and CA", async () => {
    const old = deferred<NodePage>(); let first = 0;
    const calls: (string | null)[] = [];
    vi.spyOn(api, "nodes").mockImplementation(async (_limit, after) => {
      calls.push(after);
      if (after === null) return ++first === 1 ? page(["old-first"], "old-cursor", "old-ca") : page(["fresh-first"], "fresh-cursor", "fresh-ca");
      if (after === "old-cursor") return old.promise;
      return page(["fresh-second"], null, "fresh-ca");
    });
    renderList(); await screen.findByRole("button", { name: "old-first" });
    fireEvent.click(moreButton()); refresh();
    await screen.findByRole("button", { name: "fresh-first" });
    await act(async () => old.resolve(page(["obsolete-row"], "obsolete-cursor", "obsolete-ca")));
    expect(names()).toEqual(["fresh-first"]);
    expect(screen.getByText("fresh-ca")).toBeTruthy();
    expect(screen.queryByText("obsolete-ca")).toBeNull();
    fireEvent.click(moreButton()); await screen.findByRole("button", { name: "fresh-second" });
    expect(calls).toEqual([null, "old-cursor", null, "fresh-cursor"]);
    expect(names()).toEqual(["fresh-first", "fresh-second"]);
  });

  it("a late More error does not add an error to the fresh list", async () => {
    const old = deferred<NodePage>(); let first = 0;
    vi.spyOn(api, "nodes").mockImplementation(async (_limit, after) => after !== null ? old.promise
      : ++first === 1 ? page(["old"], "cursor") : page(["fresh"]));
    renderList(); await screen.findByRole("button", { name: "old" });
    fireEvent.click(moreButton()); refresh(); await screen.findByRole("button", { name: "fresh" });
    await act(async () => old.reject(new Error("synthetic old error")));
    expect(names()).toEqual(["fresh"]); expect(screen.queryByRole("alert")).toBeNull();
  });

  it("older first-page response cannot overwrite a newer refresh", async () => {
    const old = deferred<NodePage>(); let reads = 0;
    vi.spyOn(api, "nodes").mockImplementation(async () => ++reads === 1 ? old.promise : page(["newest"], null, "newest-ca"));
    renderList(); await waitFor(() => expect(reads).toBe(1)); refresh();
    await screen.findByRole("button", { name: "newest" });
    await act(async () => old.resolve(page(["late-old"], "old-cursor", "old-ca")));
    expect(names()).toEqual(["newest"]); expect(screen.getByText("newest-ca")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Показать ещё" })).toBeNull();
  });

  it("failure of current More keeps rows and allows one retry of the same cursor", async () => {
    const retry = deferred<NodePage>(); let attempts = 0;
    const calls: (string | null)[] = [];
    vi.spyOn(api, "nodes").mockImplementation(async (_limit, after) => {
      calls.push(after); if (after === null) return page(["first"], "same-cursor");
      if (++attempts === 1) throw new Error("synthetic current failure");
      return retry.promise;
    });
    renderList(); await screen.findByRole("button", { name: "first" }); fireEvent.click(moreButton());
    await screen.findByRole("alert"); expect(names()).toEqual(["first"]);
    expect((moreButton() as HTMLButtonElement).disabled).toBe(false);
    fireEvent.click(moreButton()); await act(async () => retry.resolve(page(["second"])));
    expect(names()).toEqual(["first", "second"]); expect(screen.queryByRole("alert")).toBeNull();
    expect(calls).toEqual([null, "same-cursor", "same-cursor"]);
  });

  it("refresh clears a current page error even if the new list is empty", async () => {
    let first = 0;
    vi.spyOn(api, "nodes").mockImplementation(async (_limit, after) => {
      if (after !== null) throw new Error("synthetic current failure");
      return ++first === 1 ? page(["first"], "cursor") : page([]);
    });
    renderList(); await screen.findByRole("button", { name: "first" }); fireEvent.click(moreButton());
    await screen.findByRole("alert"); refresh(); await screen.findByText(/Нод пока нет/);
    expect(screen.queryByRole("alert")).toBeNull(); expect(screen.queryByRole("table")).toBeNull();
  });

  it("old request completion cannot unlock a newer More request", async () => {
    const old = deferred<NodePage>(); const current = deferred<NodePage>(); let first = 0;
    const calls: (string | null)[] = [];
    vi.spyOn(api, "nodes").mockImplementation(async (_limit, after) => {
      calls.push(after);
      if (after === null) return ++first === 1 ? page(["old"], "old-cursor") : page(["fresh"], "fresh-cursor");
      return after === "old-cursor" ? old.promise : current.promise;
    });
    renderList(); await screen.findByRole("button", { name: "old" }); fireEvent.click(moreButton());
    refresh(); await screen.findByRole("button", { name: "fresh" }); fireEvent.click(moreButton());
    await act(async () => old.resolve(page(["obsolete"])));
    expect(names()).toEqual(["fresh"]); expect((moreButton() as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(moreButton()); expect(calls).toEqual([null, "old-cursor", null, "fresh-cursor"]);
    await act(async () => current.resolve(page(["new-second"])));
    expect(names()).toEqual(["fresh", "new-second"]);
  });

  it("StrictMode initial effect cleanup cannot let the first read overwrite the second", async () => {
    const old = deferred<NodePage>(); let reads = 0;
    vi.spyOn(api, "nodes").mockImplementation(async () => ++reads === 1 ? old.promise : page(["live"], null, "live-ca"));
    render(<StrictMode><LangContext.Provider value="ru"><NodesScreen role="read_only" focusNew={false} onOpen={() => {}} /></LangContext.Provider></StrictMode>);
    await screen.findByRole("button", { name: "live" }); expect(reads).toBe(2);
    await act(async () => old.resolve(page(["discarded"], "old", "old-ca")));
    expect(names()).toEqual(["live"]); expect(screen.getByText("live-ca")).toBeTruthy();
  });

});
