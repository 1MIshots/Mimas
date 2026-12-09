// A scripted stand-in for the panel in component tests: each test lists
// the replies in order; every request is recorded with its headers. A route
// written without a query string answers that path with any query, unless
// the exact path with its query is listed too.
import { vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";

export type Reply = { status: number; body?: unknown; raw?: string; headers?: Record<string, string> };
export type Sent = { method: string; path: string; headers: Record<string, string>; body: unknown };

export function errorBody(code: string, ru: string, en: string) {
  return { error: code, text: { ru, en }, next: { ru: "Следующий шаг.", en: "Next step." }, correlation_id: "c1" };
}

/** Every panel here is out of recovery mode unless a test says otherwise. */
const notRecovering: Record<string, Reply[]> = {
  "GET /api/v1/recovery-mode": [{ status: 200, body: { recovery_mode: null } }],
};

export function fakePanel(given: Record<string, Reply[]>) {
  const routes = { ...notRecovering, ...given };
  const sent: Sent[] = [];
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    const path = String(input);
    const headers = { ...(init?.headers as Record<string, string>) };
    sent.push({ method, path, headers, body: init?.body ? JSON.parse(String(init.body)) : undefined });
    const queue = routes[`${method} ${path}`] ?? routes[`${method} ${path.split("?")[0]}`];
    if (!queue || queue.length === 0) {
      throw new Error(`unexpected ${method} ${path}`);
    }
    const r = queue.length > 1 ? queue.shift()! : queue[0];
    return new Response(r.status === 204 ? null : r.raw ?? JSON.stringify(r.body ?? {}), {
      status: r.status,
      headers: { "Content-Type": "application/json", ...(r.headers ?? {}) },
    });
  });
  vi.stubGlobal("fetch", fetchMock);
  return { sent, last: (method: string, path: string) => [...sent].reverse().find((s) => s.method === method && s.path === path) };
}

export const unauthenticated: Reply = { status: 401, body: errorBody("unauthenticated", "Нужен вход.", "Authentication is required.") };
export const admin = { username: "admin", role: "administrator", stage: "full" };

/** nodesPanel: a panel where the password sign-in gives a full session of the role. */
export function nodesPanel(role: string, routes: Record<string, Reply[]>): Record<string, Reply[]> {
  return {
    "GET /api/v1/whoami": [unauthenticated, { status: 200, body: { username: "admin", role, stage: "full" } }],
    "POST /api/v1/sessions": [{ status: 201, body: { csrf_token: "csrf-full", role, stage: "full" } }],
    ...routes,
  };
}

export async function signIn() {
  await screen.findByRole("heading", { name: "Вход в Mimas" });
  fireEvent.change(screen.getByLabelText("Имя"), { target: { value: "admin" } });
  fireEvent.change(screen.getByLabelText("Пароль"), { target: { value: "a long enough password" } });
  fireEvent.click(screen.getByRole("button", { name: "Войти" }));
}
