// Settings, step 6г-2: API tokens for the external bot panel and other
// programs (ADR-0017, ADR-0018). Only an Administrator; the secret is shown
// once and never kept; revoking asks first and is confirmed with TOTP.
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

const quiet: Record<string, Reply[]> = {
  "GET /api/v1/alerts": [{ status: 200, body: { alerts: [], next_after: null } }],
  "GET /api/v1/nodes": [{ status: 200, body: { nodes: [], ca_fingerprint: "", next_after: null } }],
  "GET /api/v1/me/totp": [{ status: 200, body: { enabled: true, recovery_codes_left: 10 } }],
};
const confirmRequired: Reply = {
  status: 403, body: errorBody("confirmation_required", "Нужно свежее подтверждение кодом TOTP.", "A fresh TOTP confirmation is required."),
};
const confirmed: Reply = { status: 200, body: { confirmed_until: "2099-01-01T09:05:00Z" } };

const token = (over: Record<string, unknown>) => ({
  id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", name: "billing", scopes: ["entitlements:read", "entitlements:write"],
  integration: "bot-panel", created_at: "2026-12-01T09:00:00Z", expires_at: "2099-01-01T00:00:00Z", revoked_at: null,
  last_used_at: "2026-12-07T09:00:00Z", ...over,
});
const tokens = (list: unknown[], next: string | null = null): Reply => ({ status: 200, body: { api_tokens: list, next_after: next } });
const billing = token({});
const reader = token({ id: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", name: "reports", scopes: ["users:read"], integration: null, last_used_at: null });
const old = token({ id: "cccccccc-cccc-4ccc-8ccc-cccccccccccc", name: "old-bot", expires_at: "2020-01-01T00:00:00Z" });
const revoked = token({ id: "dddddddd-dddd-4ddd-8ddd-dddddddddddd", name: "leaked", revoked_at: "2026-12-05T09:00:00Z" });

async function openTokens() {
  const menu = await screen.findByRole("navigation", { name: "Разделы" });
  fireEvent.click(within(menu).getByRole("button", { name: "Настройки" }));
  const parts = await screen.findByRole("navigation", { name: "Разделы настроек" });
  fireEvent.click(within(parts).getByRole("button", { name: "API-токены" }));
  await screen.findByRole("heading", { name: "API-токены", level: 2 });
}

async function confirmWithCode() {
  const box = await screen.findByRole("region", { name: "Подтвердите действие" });
  fireEvent.change(within(box).getByLabelText(/Код из приложения-аутентификатора/), { target: { value: "123456" } });
  fireEvent.click(within(box).getByRole("button", { name: "Подтвердить и продолжить" }));
}

describe("settings: API tokens", () => {
  it("only an Administrator has the part, and other roles never read the tokens", async () => {
    const panel = fakePanel(nodesPanel("operator", quiet));
    render(<App />);
    await signIn();
    const menu = await screen.findByRole("navigation", { name: "Разделы" });
    fireEvent.click(within(menu).getByRole("button", { name: "Настройки" }));
    const parts = await screen.findByRole("navigation", { name: "Разделы настроек" });
    expect(within(parts).queryByRole("button", { name: "API-токены" })).toBeNull();
    await screen.findByText(/TOTP включён/);
    expect(panel.sent.some((s) => s.path.startsWith("/api/v1/api-tokens"))).toBe(false);
  });

  it("lists the tokens by pages with rights, integration, use and state in words, never a secret", async () => {
    const panel = fakePanel(nodesPanel("administrator", {
      ...quiet,
      "GET /api/v1/admins": [{ status: 200, body: { admins: [] } }],
      "GET /api/v1/api-tokens?limit=100": [tokens([billing, reader], reader.id)],
      [`GET /api/v1/api-tokens?limit=100&after=${reader.id}`]: [tokens([old, revoked])],
    }));
    render(<App />);
    await signIn();
    const menu = await screen.findByRole("navigation", { name: "Разделы" });
    fireEvent.click(within(menu).getByRole("button", { name: "Настройки" }));
    const parts = await screen.findByRole("navigation", { name: "Разделы настроек" });
    expect(within(parts).getAllByRole("button").map((b) => b.textContent)).toEqual(
      ["Моя учётная запись", "Учётные записи", "API-токены", "Журнал аудита"]);
    fireEvent.click(within(parts).getByRole("button", { name: "API-токены" }));
    const table = await screen.findByRole("table", { name: "API-токены" });
    const row = (name: string) => within(table).getByText(name).closest("tr")!;
    const cells = (name: string) => within(row(name)).getAllByRole("cell").map((c) => c.textContent ?? "");
    await within(table).findByText("billing");
    expect(cells("billing").join(" | ")).toContain("Читать права");
    expect(cells("billing").join(" | ")).toContain("Выдавать и менять права");
    expect(cells("billing")).toContain("Действует");
    expect(cells("reports")).toEqual(expect.arrayContaining(["Читать пользователей", "нет", "не использовался"]));
    fireEvent.click(screen.getByRole("button", { name: "Показать ещё" }));
    await within(table).findByText("old-bot");
    expect(panel.last("GET", `/api/v1/api-tokens?limit=100&after=${reader.id}`)).toBeTruthy();
    expect(cells("old-bot")).toContain("Срок истёк");
    expect(cells("leaked").join(" ")).toMatch(/Отозван/);
    expect(within(row("billing")).getByRole("button", { name: "Отозвать токен billing" })).toBeTruthy();
    expect(within(row("old-bot")).queryByRole("button")).toBeNull();
    expect(within(row("leaked")).queryByRole("button")).toBeNull();
  });

  it("an empty list says so and a failure is not an empty list", async () => {
    fakePanel(nodesPanel("administrator", {
      ...quiet,
      "GET /api/v1/admins": [{ status: 200, body: { admins: [] } }],
      "GET /api/v1/api-tokens": [tokens([]), { status: 500, body: errorBody("internal", "Внутренняя ошибка панели.", "Internal error.") }],
    }));
    render(<App />);
    await signIn();
    await openTokens();
    await screen.findByText(/Токенов пока нет/);
    fireEvent.click(screen.getByRole("button", { name: "Обновить" }));
    expect((await screen.findByRole("alert")).textContent).toContain("Внутренняя ошибка панели.");
    expect(screen.queryByText(/Токенов пока нет/)).toBeNull();
  });

  it("checks the form before asking the panel: some right, and an integration for rights", async () => {
    const panel = fakePanel(nodesPanel("administrator", {
      ...quiet,
      "GET /api/v1/admins": [{ status: 200, body: { admins: [] } }],
      "GET /api/v1/api-tokens": [tokens([])],
    }));
    render(<App />);
    await signIn();
    await openTokens();
    const form = screen.getByRole("form", { name: "Новый токен" });
    fireEvent.change(within(form).getByLabelText(/^Название/), { target: { value: "bot" } });
    fireEvent.click(within(form).getByRole("button", { name: "Выпустить токен" }));
    expect((await within(form).findByRole("alert")).textContent).toContain("Выберите хотя бы одно право");
    fireEvent.click(within(form).getByRole("checkbox", { name: /Читать права/ }));
    fireEvent.click(within(form).getByRole("button", { name: "Выпустить токен" }));
    await waitFor(() => expect(within(form).getByRole("alert").textContent).toContain("укажите интеграцию"));
    expect(panel.sent.some((s) => s.method === "POST" && s.path === "/api/v1/api-tokens")).toBe(false);
  });

  it("issues a token after a confirmation and shows the secret once, with a way to copy it", async () => {
    const writeText = vi.fn(async () => {});
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    const created = token({ id: "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee", name: "bot", scopes: ["entitlements:read"] });
    const panel = fakePanel(nodesPanel("administrator", {
      ...quiet,
      "GET /api/v1/admins": [{ status: 200, body: { admins: [] } }],
      "GET /api/v1/api-tokens": [tokens([]), tokens([created])],
      "POST /api/v1/api-tokens": [confirmRequired, { status: 201, body: {
        id: created.id, token: "mimas_api_FAKE", name: "bot", scopes: ["entitlements:read"], integration: "billing",
        expires_at: "2027-03-08T09:00:00Z" } }],
      "POST /api/v1/sessions/current/confirmation": [confirmed],
    }));
    render(<App />);
    await signIn();
    await openTokens();
    const form = screen.getByRole("form", { name: "Новый токен" });
    expect((within(form).getByLabelText("Срок действия") as HTMLSelectElement).value).toBe("2160h");
    fireEvent.change(within(form).getByLabelText(/^Название/), { target: { value: " bot " } });
    fireEvent.click(within(form).getByRole("checkbox", { name: "Читать права (entitlements:read)" }));
    fireEvent.change(within(form).getByLabelText(/^Интеграция/), { target: { value: " billing " } });
    fireEvent.click(within(form).getByRole("button", { name: "Выпустить токен" }));
    await confirmWithCode();
    const shown = await screen.findByRole("region", { name: "Новый токен bot" });
    // The secret appears above the form: the focus goes to it, so it is seen and heard.
    await waitFor(() => expect(document.activeElement).toBe(within(shown).getByRole("heading", { name: "Новый токен bot" })));
    expect(within(shown).getByText("mimas_api_FAKE")).toBeTruthy();
    expect(within(shown).getByText(/больше его не покажет/)).toBeTruthy();
    expect(panel.last("POST", "/api/v1/api-tokens")?.body).toEqual({
      name: "bot", scopes: ["entitlements:read"], expires_in: "2160h", integration: "billing",
    });
    fireEvent.click(within(shown).getByRole("button", { name: "Скопировать токен" }));
    await within(shown).findByText("Токен скопирован.");
    expect(writeText).toHaveBeenCalledWith("mimas_api_FAKE");
    await within(await screen.findByRole("table", { name: "API-токены" })).findByText("bot");
    fireEvent.click(within(shown).getByRole("button", { name: "Токен сохранён" }));
    expect(screen.queryByText("mimas_api_FAKE")).toBeNull();
    expect((within(form).getByLabelText(/^Название/) as HTMLInputElement).value).toBe("");
  });

  it("a token without rights scopes is sent without an integration", async () => {
    const panel = fakePanel(nodesPanel("administrator", {
      ...quiet,
      "GET /api/v1/admins": [{ status: 200, body: { admins: [] } }],
      "GET /api/v1/api-tokens": [tokens([])],
      "POST /api/v1/api-tokens": [{ status: 201, body: {
        id: reader.id, token: "mimas_api_FAKE2", name: "reports", scopes: ["users:read"], integration: "", expires_at: "2027-01-07T09:00:00Z" } }],
    }));
    render(<App />);
    await signIn();
    await openTokens();
    const form = screen.getByRole("form", { name: "Новый токен" });
    fireEvent.change(within(form).getByLabelText(/^Название/), { target: { value: "reports" } });
    fireEvent.click(within(form).getByRole("checkbox", { name: /Читать пользователей/ }));
    fireEvent.change(within(form).getByLabelText("Срок действия"), { target: { value: "720h" } });
    fireEvent.click(within(form).getByRole("button", { name: "Выпустить токен" }));
    await screen.findByText("mimas_api_FAKE2");
    expect(panel.last("POST", "/api/v1/api-tokens")?.body).toEqual({ name: "reports", scopes: ["users:read"], expires_in: "720h" });
  });

  it("revoking asks first, then is confirmed with a code; cancelling sends nothing", async () => {
    const panel = fakePanel(nodesPanel("administrator", {
      ...quiet,
      "GET /api/v1/admins": [{ status: 200, body: { admins: [] } }],
      "GET /api/v1/api-tokens": [tokens([billing]), tokens([{ ...billing, revoked_at: "2026-12-08T10:00:00Z" }])],
      [`DELETE /api/v1/api-tokens/${billing.id}`]: [confirmRequired, { status: 204 }],
      "POST /api/v1/sessions/current/confirmation": [confirmed],
    }));
    render(<App />);
    await signIn();
    await openTokens();
    const table = await screen.findByRole("table", { name: "API-токены" });
    fireEvent.click(await within(table).findByRole("button", { name: "Отозвать токен billing" }));
    let ask = await screen.findByRole("region", { name: "Отозвать токен billing?" });
    // The question is below a list that may be long: the focus goes to it.
    await waitFor(() => expect(document.activeElement).toBe(within(ask).getByRole("heading", { name: "Отозвать токен billing?" })));
    expect(within(ask).getByText(/сразу потеряет доступ/)).toBeTruthy();
    fireEvent.click(within(ask).getByRole("button", { name: "Отмена" }));
    expect(screen.queryByRole("region", { name: "Отозвать токен billing?" })).toBeNull();
    expect(panel.sent.some((s) => s.method === "DELETE")).toBe(false);

    fireEvent.click(within(table).getByRole("button", { name: "Отозвать токен billing" }));
    ask = await screen.findByRole("region", { name: "Отозвать токен billing?" });
    fireEvent.click(within(ask).getByRole("button", { name: "Да, отозвать" }));
    await confirmWithCode();
    await screen.findByText(/Токен billing отозван/);
    expect(panel.sent.filter((s) => s.method === "DELETE")).toHaveLength(2);
    expect(panel.last("DELETE", `/api/v1/api-tokens/${billing.id}`)?.headers["X-Mimas-CSRF"]).toBe("csrf-full");
    await waitFor(() => expect(within(screen.getByRole("table", { name: "API-токены" })).queryByRole("button")).toBeNull());
  });
});
