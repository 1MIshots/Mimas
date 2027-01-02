// Ordinary read-only Nodes pagination: delayed responses never mix generations.
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "./App";
import { api, setCsrf, type Node } from "./api";
import { fakePanel, nodesPanel, signIn } from "./fakePanel";

beforeEach(() => {
  window.localStorage.clear();
  window.localStorage.setItem("mimas.lang", "ru");
  setCsrf(null);
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.restoreAllMocks(); });

const node = (name: string): Node => ({
  id: name, name, created_at: "2026-12-01T00:00:00Z", online: false,
  last_seen_at: null, agent_version: "", protocol_version: 0, certificate: null,
});
const page = (names: string[], next_after: string | null = null) => ({
  nodes: names.map(node), ca_fingerprint: "synthetic-ca", next_after,
});
function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((yes) => { resolve = yes; });
  return { promise, resolve };
}
async function openNodes() {
  fakePanel(nodesPanel("read_only", {
    "GET /api/v1/alerts": [{ status: 200, body: { alerts: [], next_after: null } }],
    "GET /api/v1/nodes": [{ status: 200, body: page([]) }],
  }));
  render(<App />);
  await signIn();
  const nav = await screen.findByRole("navigation", { name: "Разделы" });
  fireEvent.click(within(nav).getByRole("button", { name: "Ноды" }));
  return await screen.findByRole("table", { name: "Ноды" });
}

describe("Nodes pagination generations", () => {
  it("one pending next-page read cannot be duplicated by repeated clicks", async () => {
    const later = deferred<ReturnType<typeof page>>();
    const read = vi.spyOn(api, "nodes").mockImplementation(async (limit, after) => {
      if (limit === 500) return page([]);
      if (after) return later.promise;
      return page(["first"], "cursor-one");
    });
    const table = await openNodes();
    const more = screen.getByRole("button", { name: "Показать ещё" });
    act(() => { fireEvent.click(more); fireEvent.click(more); });
    expect(read.mock.calls.filter(([, after]) => after === "cursor-one")).toHaveLength(1);
    expect((more as HTMLButtonElement).disabled).toBe(true);
    await act(async () => { later.resolve(page(["second"])); });
    expect(within(table).getAllByRole("row")).toHaveLength(3);
    expect(within(table).getAllByRole("button", { name: "second" })).toHaveLength(1);
  });

  it("refresh discards an older next-page success instead of appending it", async () => {
    const later = deferred<ReturnType<typeof page>>();
    let first = 0;
    vi.spyOn(api, "nodes").mockImplementation(async (limit, after) => {
      if (limit === 500) return page([]);
      if (after) return later.promise;
      return page([++first === 1 ? "old-first" : "new-first"], first === 1 ? "old-cursor" : null);
    });
    await openNodes();
    fireEvent.click(screen.getByRole("button", { name: "Показать ещё" }));
    fireEvent.click(screen.getByRole("button", { name: "Обновить" }));
    await screen.findByRole("button", { name: "new-first" });
    await act(async () => { later.resolve(page(["old-second"], "old-next")); });
    const table = screen.getByRole("table", { name: "Ноды" });
    expect(within(table).getAllByRole("row")).toHaveLength(2);
    expect(screen.queryByRole("button", { name: "old-second" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Показать ещё" })).toBeNull();
  });
});
