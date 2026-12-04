// A scripted stand-in for the panel in component tests: each test lists
// the replies in order; every request is recorded with its headers.
import { vi } from "vitest";

export type Reply = { status: number; body?: unknown; headers?: Record<string, string> };
export type Sent = { method: string; path: string; headers: Record<string, string>; body: unknown };

export function errorBody(code: string, ru: string, en: string) {
  return { error: code, text: { ru, en }, next: { ru: "Следующий шаг.", en: "Next step." }, correlation_id: "c1" };
}

export function fakePanel(routes: Record<string, Reply[]>) {
  const sent: Sent[] = [];
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    const path = String(input);
    const headers = { ...(init?.headers as Record<string, string>) };
    sent.push({ method, path, headers, body: init?.body ? JSON.parse(String(init.body)) : undefined });
    const queue = routes[`${method} ${path}`];
    if (!queue || queue.length === 0) {
      throw new Error(`unexpected ${method} ${path}`);
    }
    const r = queue.length > 1 ? queue.shift()! : queue[0];
    return new Response(r.status === 204 ? null : JSON.stringify(r.body ?? {}), {
      status: r.status,
      headers: { "Content-Type": "application/json", ...(r.headers ?? {}) },
    });
  });
  vi.stubGlobal("fetch", fetchMock);
  return { sent, last: (method: string, path: string) => [...sent].reverse().find((s) => s.method === method && s.path === path) };
}

export const unauthenticated: Reply = { status: 401, body: errorBody("unauthenticated", "Нужен вход.", "Authentication is required.") };
export const admin = { username: "admin", role: "administrator", stage: "full" };
