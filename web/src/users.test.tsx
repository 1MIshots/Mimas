// Users and rights (read only: the external panel is their source,
// ADR-0018) and the audit log with its export (ADR-0025 §13, MIM-SEC-004):
// pages, honest states of usage, the export only for an Administrator and
// only after a fresh TOTP confirmation.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { App } from "./App";
import { setCsrf } from "./api";
import { errorBody, fakePanel, nodesPanel, signIn, type Reply } from "./fakePanel";

beforeEach(() => {
  window.localStorage.clear();
  window.localStorage.setItem("mimas.lang", "ru");
  setCsrf(null);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const quiet = {
  "GET /api/v1/alerts": [{ status: 200, body: { alerts: [], next_after: null } }],
  "GET /api/v1/nodes": [{ status: 200, body: { nodes: [], ca_fingerprint: "", next_after: null } }],
  "GET /api/v1/me/totp": [{ status: 200, body: { enabled: true, recovery_codes_left: 10 } }],
};

async function open(section: string) {
  const menu = await screen.findByRole("navigation", { name: "Разделы" });
  fireEvent.click(within(menu).getByRole("button", { name: section }));
  await screen.findByRole("heading", { name: section, level: 1 });
}

async function openAudit() {
  await open("Настройки");
  const parts = screen.getByRole("navigation", { name: "Разделы настроек" });
  fireEvent.click(within(parts).getByRole("button", { name: "Журнал аудита" }));
}

const right = (over: Record<string, unknown>) => ({
  external_id: "sub-1", user_handle: "u_alice", version: 3, state: "active", effective: "active",
  valid_until: "2027-01-01T00:00:00Z", quota_bytes: 10737418240, change_seq: 5, updated_at: "2026-12-04T09:00:00Z", ...over,
});

describe("users and rights", () => {
  it("the menu keeps the order of ТЗ §14.1 with only the sections that exist", async () => {
    fakePanel(nodesPanel("read_only", quiet));
    render(<App />);
    await signIn();
    const menu = await screen.findByRole("navigation", { name: "Разделы" });
    expect(within(menu).getAllByRole("button").map((b) => b.textContent)).toEqual(["Дашборд", "Пользователи", "Ноды", "Настройки"]);
  });

  it("lists the technical users read-only, saying where they come from", async () => {
    fakePanel(nodesPanel("operator", {
      ...quiet,
      "GET /api/v1/users": [{ status: 200, body: { users: [
        { id: "1", handle: "u_alice", display_name: "Alice" }, { id: "2", handle: "u_bob", display_name: null },
      ], next_after: null } }],
    }));
    render(<App />);
    await signIn();
    await open("Пользователи");
    const table = await screen.findByRole("table", { name: "Технические пользователи" });
    await within(table).findByText("u_alice");
    expect(within(table).getByText("Alice")).toBeTruthy();
    expect(within(table).getByText("без имени")).toBeTruthy();
    expect(screen.getByText(/Права выдаёт внешняя панель/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Создать|Добавить|Изменить|Удалить/ })).toBeNull();
  });

  it("an empty list says how users appear, and a failure is not an empty list", async () => {
    fakePanel(nodesPanel("operator", {
      ...quiet,
      "GET /api/v1/users": [
        { status: 200, body: { users: [], next_after: null } },
        { status: 500, body: errorBody("internal", "Внутренняя ошибка панели.", "Internal error.") },
      ],
    }));
    render(<App />);
    await signIn();
    await open("Пользователи");
    await screen.findByText(/Пользователей пока нет/);
    fireEvent.click(screen.getAllByRole("button", { name: "Обновить" })[0]);
    expect((await screen.findByRole("alert")).textContent).toContain("Внутренняя ошибка панели.");
    expect(screen.queryByText(/Пользователей пока нет/)).toBeNull();
  });

  it("reads the rights of an integration and the usage of a right, telling a confirmed zero from no reports", async () => {
    const panel = fakePanel(nodesPanel("read_only", {
      ...quiet,
      "GET /api/v1/users": [{ status: 200, body: { users: [], next_after: null } }],
      "GET /api/v1/admin/integrations/billing/entitlements": [{ status: 200, body: { entitlements: [
        right({}), right({ external_id: "sub-2", effective: "expired", valid_until: null, quota_bytes: null }),
        right({ external_id: "sub-3", effective: "revoked", state: "revoked" }),
      ], next_after: null } }],
      "GET /api/v1/admin/integrations/billing/entitlements/sub-1/usage": [{ status: 200, body: {
        external_id: "sub-1", usage: { up: 0, down: 0, uncertain: false, state: "confirmed", last_report_at: "2026-12-04T09:00:00Z", stale_nodes: [] } } }],
      "GET /api/v1/admin/integrations/billing/entitlements/sub-2/usage": [{ status: 200, body: {
        external_id: "sub-2", usage: { up: 0, down: 0, uncertain: false, state: "no_reports", last_report_at: null, stale_nodes: [] } } }],
    }));
    render(<App />);
    await signIn();
    await open("Пользователи");
    fireEvent.change(screen.getByLabelText(/Имя интеграции/), { target: { value: " billing " } });
    fireEvent.click(screen.getByRole("button", { name: "Показать права" }));
    const table = await screen.findByRole("table", { name: "Права интеграции billing" });
    await within(table).findByText("sub-1");
    expect(panel.last("GET", "/api/v1/admin/integrations/billing/entitlements?limit=100")).toBeTruthy();
    const cells = (id: string) => within(within(table).getByText(id).closest("tr")!).getAllByRole("cell").map((c) => c.textContent);
    expect(cells("sub-1")).toContain("Действует");
    expect(cells("sub-1")).toContain("10 ГиБ");
    expect(cells("sub-2")).toEqual(expect.arrayContaining(["Срок истёк", "бессрочно", "без лимита"]));
    expect(cells("sub-3")).toContain("Отозвано");

    fireEvent.click(within(table).getByRole("button", { name: "sub-1" }));
    const usage = await screen.findByRole("region", { name: "Учёт трафика sub-1" });
    await within(usage).findByText("Подтверждено всеми нодами");
    expect(within(usage).getAllByText(/: 0 Б$/)).toHaveLength(2);

    fireEvent.click(within(table).getByRole("button", { name: "sub-2" }));
    const none = await screen.findByRole("region", { name: "Учёт трафика sub-2" });
    await within(none).findByText("Ноды ещё не присылали учёт");
    expect(within(none).queryByText(/0 Б/)).toBeNull();
  });

  it("a stale or uncertain usage says so in words and names the stale nodes", async () => {
    fakePanel(nodesPanel("read_only", {
      ...quiet,
      "GET /api/v1/users": [{ status: 200, body: { users: [], next_after: null } }],
      "GET /api/v1/admin/integrations/billing/entitlements": [{ status: 200, body: { entitlements: [right({})], next_after: null } }],
      "GET /api/v1/admin/integrations/billing/entitlements/sub-1/usage": [{ status: 200, body: {
        external_id: "sub-1", usage: { up: 1536, down: 1048576, uncertain: true, state: "uncertain", last_report_at: "2026-12-04T09:00:00Z",
          stale_nodes: ["node-a"] } } }],
    }));
    render(<App />);
    await signIn();
    await open("Пользователи");
    fireEvent.change(screen.getByLabelText(/Имя интеграции/), { target: { value: "billing" } });
    fireEvent.click(screen.getByRole("button", { name: "Показать права" }));
    fireEvent.click(await screen.findByRole("button", { name: "sub-1" }));
    const usage = await screen.findByRole("region", { name: "Учёт трафика sub-1" });
    await within(usage).findByText(/Часть учёта потеряна/);
    expect(within(usage).getByText(/1,5 КиБ/)).toBeTruthy();
    expect(within(usage).getByText(/1 МиБ/)).toBeTruthy();
    expect(within(usage).getByText(/node-a/)).toBeTruthy();
  });
});

const events = (list: unknown[], next: string | null = null): Reply => ({ status: 200, body: { events: list, next_after: next } });
const event = (id: number, action: string, kind = "admin") => ({
  id, occurred_at: "2026-12-04T09:00:00Z", actor: { kind, id: "a1" }, action, target_kind: "admin", target_id: "t1",
  outcome: "success", details: { username: "admin" },
});

describe("audit log", () => {
  it("is in Settings: pages, filters, who did what in words, details on request", async () => {
    const panel = fakePanel(nodesPanel("read_only", {
      ...quiet,
      "GET /api/v1/audit?limit=100": [events([event(1, "admin.login"), event(2, "node.create", "host")], "2")],
      "GET /api/v1/audit?limit=100&after=2": [events([event(3, "audit.export", "api_token")])],
      "GET /api/v1/audit?limit=100&action=admin.login": [events([event(1, "admin.login")])],
    }));
    render(<App />);
    await signIn();
    await openAudit();
    const table = await screen.findByRole("table", { name: "Журнал аудита" });
    await within(table).findByText("node.create");
    expect(within(table).getAllByText("Администратор").length).toBe(1);
    expect(within(table).getByText("Сервер панели")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Показать ещё" }));
    await within(table).findByText("audit.export");
    expect(within(table).getByText("API-токен")).toBeTruthy();
    expect(within(table).getAllByText("Подробности", { selector: "summary" })).toHaveLength(3);

    fireEvent.change(screen.getByLabelText("Действие"), { target: { value: " admin.login " } });
    fireEvent.click(screen.getByRole("button", { name: "Применить" }));
    await waitFor(() => expect(within(screen.getByRole("table", { name: "Журнал аудита" })).queryByText("node.create")).toBeNull());
    expect(panel.last("GET", "/api/v1/audit?limit=100&action=admin.login")).toBeTruthy();
    expect(screen.getByText(/только Администратор/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Скачать журнал/ })).toBeNull();
  });

  it("an Administrator downloads every page after confirming the session with a TOTP code", async () => {
    const created: Blob[] = [];
    vi.stubGlobal("URL", Object.assign(URL, {
      createObjectURL: vi.fn((b: Blob) => {
        created.push(b);
        return "blob:mimas-audit";
      }),
      revokeObjectURL: vi.fn(),
    }));
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    const line = (id: number) => JSON.stringify(event(id, "admin.login")) + "\n";
    const panel = fakePanel(nodesPanel("administrator", {
      ...quiet,
      "GET /api/v1/audit": [events([event(1, "admin.login")])],
      "POST /api/v1/audit/export?limit=500": [
        { status: 403, body: errorBody("confirmation_required", "Нужно свежее подтверждение кодом TOTP.", "Confirm.") },
        { status: 200, raw: line(1) + line(2), headers: { "Content-Type": "application/x-ndjson", "X-Mimas-Audit-Through": "3", "X-Mimas-Next-After": "2" } },
      ],
      "POST /api/v1/audit/export?limit=500&after=2&through=3": [
        { status: 200, raw: line(3), headers: { "Content-Type": "application/x-ndjson", "X-Mimas-Audit-Through": "3" } },
      ],
      "POST /api/v1/sessions/current/confirmation": [{ status: 200, body: { confirmed_until: "2026-12-04T09:05:00Z" } }],
    }));
    render(<App />);
    await signIn();
    await openAudit();
    fireEvent.click(await screen.findByRole("button", { name: "Скачать журнал (NDJSON)" }));
    const code = await screen.findByLabelText(/Код из приложения/);
    expect(screen.getByText(/Нужно свежее подтверждение/)).toBeTruthy();
    fireEvent.change(code, { target: { value: " 123456 " } });
    fireEvent.click(screen.getByRole("button", { name: "Подтвердить и продолжить" }));
    await screen.findByText("Журнал скачан, записей: 3.");
    const confirm = panel.last("POST", "/api/v1/sessions/current/confirmation")!;
    expect(confirm.body).toEqual({ code: "123456" });
    expect(confirm.headers["X-Mimas-CSRF"]).toBe("csrf-full");
    expect(panel.last("POST", "/api/v1/audit/export?limit=500&after=2&through=3")!.headers["X-Mimas-CSRF"]).toBe("csrf-full");
    expect(created).toHaveLength(1);
    expect(await created[0].text()).toBe(line(1) + line(2) + line(3));
  });

  it("a wrong confirmation code downloads nothing and says why", async () => {
    const createObjectURL = vi.fn(() => "blob:x");
    vi.stubGlobal("URL", Object.assign(URL, { createObjectURL, revokeObjectURL: vi.fn() }));
    const panel = fakePanel(nodesPanel("administrator", {
      ...quiet,
      "GET /api/v1/audit": [events([])],
      "POST /api/v1/audit/export?limit=500": [
        { status: 403, body: errorBody("confirmation_required", "Нужно свежее подтверждение кодом TOTP.", "Confirm.") },
      ],
      "POST /api/v1/sessions/current/confirmation": [
        { status: 401, body: errorBody("invalid_code", "Неверный код.", "Invalid code.") },
      ],
    }));
    render(<App />);
    await signIn();
    await openAudit();
    await screen.findByText(/Записей в журнале нет/);
    fireEvent.click(screen.getByRole("button", { name: "Скачать журнал (NDJSON)" }));
    fireEvent.change(await screen.findByLabelText(/Код из приложения/), { target: { value: "000000" } });
    fireEvent.click(screen.getByRole("button", { name: "Подтвердить и продолжить" }));
    expect((await screen.findByRole("alert")).textContent).toContain("Неверный код.");
    expect(createObjectURL).not.toHaveBeenCalled();
    // The export is not tried again without a confirmed session.
    expect(panel.sent.filter((s) => s.path.startsWith("/api/v1/audit/export"))).toHaveLength(1);
    expect(screen.getByLabelText(/Код из приложения/)).toBeTruthy();
  });
});
