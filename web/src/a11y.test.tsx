// Automated accessibility checks of every screen with axe-core (ADR-0022
// п. 8, В13-а). They do not replace the manual check R22 (§14.7). jsdom has
// no layout, so axe cannot measure colour contrast: that rule is off here
// and stays for the manual check.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import axe from "axe-core";
import { App } from "./App";
import { setCsrf } from "./api";
import { admin, errorBody, fakePanel, nodesPanel, signIn, unauthenticated } from "./fakePanel";

async function violations() {
  const result = await axe.run(document.body, { rules: { "color-contrast": { enabled: false } } });
  return result.violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`);
}

function type(label: RegExp | string, value: string) {
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
}

beforeEach(() => {
  window.localStorage.setItem("mimas.lang", "ru");
  setCsrf(null);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("accessibility", () => {
  it("sign-in, its error, the second step, TOTP, the codes and the shell have no axe violations", async () => {
    fakePanel({
      "GET /api/v1/whoami": [unauthenticated, { status: 200, body: admin }],
      "POST /api/v1/sessions": [
        { status: 401, body: errorBody("invalid_credentials", "Неверное имя или пароль.", "Invalid username or password.") },
        { status: 201, body: { csrf_token: "c1", role: "administrator", stage: "second_factor" } },
      ],
      "POST /api/v1/sessions/current/second-factor": [{ status: 201, body: { csrf_token: "c2", role: "administrator", stage: "recovery" } }],
      "POST /api/v1/me/totp/enrollment": [{ status: 201, body: { secret: "JBSWY3DPEHPK3PXP", otpauth_uri: "otpauth://totp/Mimas:admin?secret=JBSWY3DPEHPK3PXP" } }],
      "POST /api/v1/me/totp/enrollment/confirm": [{ status: 201, body: { recovery_codes: ["aaaa-bbbb-cccc-dddd"], stage: "full", csrf_token: "c3" } }],
    });
    render(<App />);
    await screen.findByRole("heading", { name: "Вход в Mimas" });
    expect(await violations()).toEqual([]);

    type("Имя", "admin");
    type("Пароль", "wrong");
    fireEvent.click(screen.getByRole("button", { name: "Войти" }));
    await screen.findByRole("alert");
    expect(await violations()).toEqual([]);

    fireEvent.click(screen.getByRole("button", { name: "Войти" }));
    await screen.findByRole("heading", { name: "Второй шаг входа" });
    expect(await violations()).toEqual([]);

    fireEvent.click(screen.getByRole("button", { name: /ввести код восстановления/ }));
    type("Код восстановления", "aaaa-bbbb-cccc-dddd");
    fireEvent.click(screen.getByRole("button", { name: "Подтвердить" }));
    await screen.findByRole("img", { name: "QR-код для приложения-аутентификатора" });
    expect(await violations()).toEqual([]);

    type(/Код из приложения/, "123456");
    fireEvent.click(screen.getByRole("button", { name: "Включить TOTP" }));
    await screen.findByRole("heading", { name: "Коды восстановления" });
    expect(await violations()).toEqual([]);

    fireEvent.click(screen.getByRole("button", { name: "Я сохранил коды" }));
    await screen.findByText("admin");
    expect(await violations()).toEqual([]);
  });

  it("the first start screen has no axe violations", async () => {
    fakePanel({ "GET /api/v1/whoami": [unauthenticated] });
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: /Первый запуск/ }));
    await screen.findByRole("heading", { name: "Первый запуск" });
    expect(await violations()).toEqual([]);
  });

  it("the Dashboard, its empty state, the node list and a node card with its token have no axe violations", async () => {
    const node = {
      id: "11111111-1111-4111-8111-111111111111", name: "eu-1", created_at: "2026-12-01T00:00:00Z", online: false,
      last_seen_at: "2026-12-04T10:00:00Z", agent_version: "0.1.0", protocol_version: 1,
      certificate: { serial: "0a1b", issued_at: "2026-12-01T00:00:00Z", not_after: "2027-03-01T00:00:00Z" },
    };
    const alert = {
      id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", code: "admin.recovered", severity: "critical", state: "open",
      first_seen_at: "2026-12-04T09:00:00Z", last_seen_at: "2026-12-04T09:30:00Z", occurrences: 1,
      text: { ru: "Доступ восстановлен с сервера.", en: "Access was recovered." }, next: { ru: "Проверьте.", en: "Check." },
    };
    fakePanel(nodesPanel("administrator", {
      "GET /api/v1/alerts": [{ status: 200, body: { alerts: [alert], next_after: null } }],
      "GET /api/v1/nodes": [
        { status: 200, body: { nodes: [], ca_fingerprint: "sha256:ab", next_after: null } },
        { status: 200, body: { nodes: [node], ca_fingerprint: "sha256:ab", next_after: null } },
      ],
      [`GET /api/v1/nodes/${node.id}/commands`]: [{ status: 200, body: { commands: [{
        id: "c1", seq: 1, kind: "ping", state: "needs_check", created_at: "2026-12-04T09:00:00Z", deadline: "2026-12-04T09:10:00Z",
        delivered_at: null, delivery_count: 1, finished_at: null, reason: "", blocked_reason: "", resolution: null }], next_after: null } }],
      [`GET /api/v1/nodes/${node.id}/access`]: [{ status: 200, body: { instances: [{ engine_instance: "xray-main", seq: 2,
        hash: "h", applied_seq: 2, applied_at: "2026-12-04T09:00:00Z", in_sync: true, rights: [] }], next_after: null } }],
      [`POST /api/v1/nodes/${node.id}/enrollment-tokens`]: [{ status: 201, body: {
        node_id: node.id, token: "mimas_enroll_x", expires_at: "2026-12-04T11:00:00Z", ca_fingerprint: "sha256:ab" } }],
    }));
    render(<App />);
    await signIn();
    await screen.findByText("Доступ восстановлен с сервера.");
    await screen.findByText("Нод пока нет.");
    expect(await violations()).toEqual([]);

    fireEvent.click(screen.getByRole("button", { name: "Добавить ноду" }));
    await screen.findByRole("button", { name: "eu-1" });
    expect(await violations()).toEqual([]);

    fireEvent.click(screen.getByRole("button", { name: "eu-1" }));
    await screen.findByText("Нужна проверка");
    await screen.findByText("xray-main");
    fireEvent.click(screen.getByRole("button", { name: "Выпустить токен регистрации" }));
    await screen.findByText("mimas_enroll_x");
    expect(await violations()).toEqual([]);
  });

  it("Users with rights and usage, the audit log and the confirmation box have no axe violations", async () => {
    const quiet = {
      "GET /api/v1/alerts": [{ status: 200, body: { alerts: [], next_after: null } }],
      "GET /api/v1/nodes": [{ status: 200, body: { nodes: [], ca_fingerprint: "", next_after: null } }],
    };
    fakePanel(nodesPanel("administrator", {
      ...quiet,
      "GET /api/v1/users": [{ status: 200, body: { users: [{ id: "1", handle: "u_alice", display_name: null }], next_after: null } }],
      "GET /api/v1/admin/integrations/billing/entitlements": [{ status: 200, body: { entitlements: [{
        external_id: "sub-1", user_handle: "u_alice", version: 1, state: "active", effective: "active", valid_until: null,
        quota_bytes: null, change_seq: 1, updated_at: "2026-12-04T09:00:00Z" }], next_after: null } }],
      "GET /api/v1/admin/integrations/billing/entitlements/sub-1/usage": [{ status: 200, body: { external_id: "sub-1", usage: {
        up: 10, down: 20, uncertain: false, state: "stale", last_report_at: "2026-12-04T09:00:00Z", stale_nodes: ["n1"] } } }],
      "GET /api/v1/audit": [{ status: 200, body: { events: [{ id: 1, occurred_at: "2026-12-04T09:00:00Z", actor: { kind: "admin", id: "a" },
        action: "admin.login", target_kind: "admin", target_id: "a", outcome: "success", details: {} }], next_after: null } }],
      "POST /api/v1/audit/export": [{ status: 403, body: errorBody("confirmation_required", "Нужно подтверждение.", "Confirm.") }],
      "GET /api/v1/me/totp": [{ status: 200, body: { enabled: true, recovery_codes_left: 10 } }],
    }));
    render(<App />);
    await signIn();
    const menu = await screen.findByRole("navigation", { name: "Разделы" });
    fireEvent.click(within(menu).getByRole("button", { name: "Пользователи" }));
    await screen.findByText("u_alice");
    type(/Имя интеграции/, "billing");
    fireEvent.click(screen.getByRole("button", { name: "Показать права" }));
    fireEvent.click(await screen.findByRole("button", { name: "sub-1" }));
    await screen.findByText(/давно не присылала учёт/);
    expect(await violations()).toEqual([]);

    fireEvent.click(within(menu).getByRole("button", { name: "Настройки" }));
    const parts = await screen.findByRole("navigation", { name: "Разделы настроек" });
    fireEvent.click(within(parts).getByRole("button", { name: "Журнал аудита" }));
    await screen.findByText("admin.login");
    fireEvent.click(screen.getByRole("button", { name: "Скачать журнал (NDJSON)" }));
    await screen.findByLabelText(/Код из приложения/);
    expect(await violations()).toEqual([]);
  });

  it("My account with a new app being bound, and the accounts with a card and the confirmation box have no axe violations", async () => {
    const me = "11111111-1111-4111-8111-111111111111";
    fakePanel(nodesPanel("administrator", {
      "GET /api/v1/whoami": [unauthenticated, { status: 200, body: { admin_id: me, username: "admin", role: "administrator", stage: "full" } }],
      "GET /api/v1/alerts": [{ status: 200, body: { alerts: [], next_after: null } }],
      "GET /api/v1/nodes": [{ status: 200, body: { nodes: [], ca_fingerprint: "", next_after: null } }],
      "GET /api/v1/me/totp": [{ status: 200, body: { enabled: true, recovery_codes_left: 1 } }],
      "POST /api/v1/me/totp/enrollment": [{ status: 201, body: {
        secret: "JBSWY3DPEHPK3PXP", otpauth_uri: "otpauth://totp/Mimas:admin?secret=JBSWY3DPEHPK3PXP", expires_at: "2026-12-08T09:10:00Z" } }],
      "GET /api/v1/admins": [{ status: 200, body: { admins: [
        { id: me, username: "admin", role: "administrator", created_at: "2026-12-01T09:00:00Z", disabled_at: null },
        { id: "2", username: "bob", role: "read_only", created_at: "2026-12-01T09:00:00Z", disabled_at: "2026-12-05T09:00:00Z" },
      ] } }],
      "PATCH /api/v1/admins/2": [{ status: 403, body: errorBody("confirmation_required", "Нужно подтверждение.", "Confirm.") }],
    }));
    render(<App />);
    await signIn();
    const menu = await screen.findByRole("navigation", { name: "Разделы" });
    fireEvent.click(within(menu).getByRole("button", { name: "Настройки" }));
    fireEvent.click(await screen.findByRole("button", { name: "Привязать другое приложение" }));
    await screen.findByText("JBSWY3DPEHPK3PXP");
    await screen.findByText(/осталось мало/);
    expect(await violations()).toEqual([]);

    const parts = screen.getByRole("navigation", { name: "Разделы настроек" });
    fireEvent.click(within(parts).getByRole("button", { name: "Учётные записи" }));
    fireEvent.click(await screen.findByRole("button", { name: "bob" }));
    fireEvent.click(await screen.findByRole("button", { name: "Включить учётную запись" }));
    await screen.findByRole("region", { name: "Подтвердите действие" });
    expect(await violations()).toEqual([]);
  });

  it("API tokens with the list, the question before revoking and a new token have no axe violations", async () => {
    const tok = (id: string, name: string, over: Record<string, unknown> = {}) => ({
      id, name, scopes: ["entitlements:read"], integration: "bot-panel", created_at: "2026-12-01T09:00:00Z",
      expires_at: "2099-01-01T00:00:00Z", revoked_at: null, last_used_at: null, ...over,
    });
    fakePanel(nodesPanel("administrator", {
      "GET /api/v1/alerts": [{ status: 200, body: { alerts: [], next_after: null } }],
      "GET /api/v1/nodes": [{ status: 200, body: { nodes: [], ca_fingerprint: "", next_after: null } }],
      "GET /api/v1/me/totp": [{ status: 200, body: { enabled: true, recovery_codes_left: 10 } }],
      "GET /api/v1/api-tokens": [{ status: 200, body: { api_tokens: [
        tok("1", "billing"), tok("2", "old", { revoked_at: "2026-12-05T09:00:00Z", integration: null, scopes: ["users:read"] }),
      ], next_after: null } }],
      "POST /api/v1/api-tokens": [{ status: 201, body: {
        id: "3", token: "mimas_api_FAKE", name: "bot", scopes: ["users:read"], integration: "", expires_at: "2027-03-08T09:00:00Z" } }],
    }));
    render(<App />);
    await signIn();
    const menu = await screen.findByRole("navigation", { name: "Разделы" });
    fireEvent.click(within(menu).getByRole("button", { name: "Настройки" }));
    const parts = await screen.findByRole("navigation", { name: "Разделы настроек" });
    fireEvent.click(within(parts).getByRole("button", { name: "API-токены" }));
    fireEvent.click(await screen.findByRole("button", { name: "Отозвать токен billing" }));
    await screen.findByRole("region", { name: "Отозвать токен billing?" });
    const form = screen.getByRole("form", { name: "Новый токен" });
    fireEvent.change(within(form).getByLabelText(/^Название/), { target: { value: "bot" } });
    fireEvent.click(within(form).getByRole("checkbox", { name: /Читать пользователей/ }));
    fireEvent.click(within(form).getByRole("button", { name: "Выпустить токен" }));
    await screen.findByText("mimas_api_FAKE");
    expect(await violations()).toEqual([]);
  });

  it("the heading of a new screen takes the focus", async () => {
    fakePanel({ "GET /api/v1/whoami": [unauthenticated] });
    render(<App />);
    const heading = await screen.findByRole("heading", { name: "Вход в Mimas" });
    // The focus moves in an effect after the render: wait for it, under load too.
    await waitFor(() => expect(document.activeElement).toBe(heading));
  });
});
