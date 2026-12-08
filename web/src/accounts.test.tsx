// Settings, step 6г-1: the caller's own account (password, TOTP, recovery
// codes, another authenticator app) and, for an Administrator, the
// accounts and their roles (ADR-0023). Every dangerous operation goes
// through the panel's fresh TOTP confirmation; the UI only offers what the
// role may do, the panel checks it again.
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

const me = { admin_id: "11111111-1111-4111-8111-111111111111", username: "admin" };
const quiet = (role: string): Record<string, Reply[]> => ({
  "GET /api/v1/whoami": [
    { status: 401, body: errorBody("unauthenticated", "Нужен вход.", "Authentication is required.") },
    { status: 200, body: { ...me, role, stage: "full" } },
  ],
  "GET /api/v1/alerts": [{ status: 200, body: { alerts: [], next_after: null } }],
  "GET /api/v1/nodes": [{ status: 200, body: { nodes: [], ca_fingerprint: "", next_after: null } }],
  "GET /api/v1/me/totp": [{ status: 200, body: { enabled: true, recovery_codes_left: 10 } }],
  "GET /api/v1/audit": [{ status: 200, body: { events: [], next_after: null } }],
});
const confirmRequired: Reply = {
  status: 403, body: errorBody("confirmation_required", "Нужно свежее подтверждение кодом TOTP.", "A fresh TOTP confirmation is required."),
};
const confirmed: Reply = { status: 200, body: { confirmed_until: "2026-12-08T09:05:00Z" } };

async function openSettings(part?: string) {
  const menu = await screen.findByRole("navigation", { name: "Разделы" });
  fireEvent.click(within(menu).getByRole("button", { name: "Настройки" }));
  await screen.findByRole("heading", { name: "Настройки", level: 1 });
  if (part) {
    const parts = screen.getByRole("navigation", { name: "Разделы настроек" });
    fireEvent.click(within(parts).getByRole("button", { name: part }));
  }
}

async function confirmWithCode() {
  const box = await screen.findByRole("region", { name: "Подтвердите действие" });
  fireEvent.change(within(box).getByLabelText(/Код из приложения-аутентификатора/), { target: { value: "123456" } });
  fireEvent.click(within(box).getByRole("button", { name: "Подтвердить и продолжить" }));
}

describe("settings: own account", () => {
  it("the parts of Settings follow the role: only an Administrator sees the accounts", async () => {
    fakePanel(nodesPanel("operator", quiet("operator")));
    render(<App />);
    await signIn();
    await openSettings();
    const parts = screen.getByRole("navigation", { name: "Разделы настроек" });
    expect(within(parts).getAllByRole("button").map((b) => b.textContent)).toEqual(["Моя учётная запись", "Журнал аудита"]);
    expect(within(parts).getByRole("button", { name: "Моя учётная запись" }).getAttribute("aria-current")).toBe("page");
    await screen.findByText(/TOTP включён/);
    fireEvent.click(within(parts).getByRole("button", { name: "Журнал аудита" }));
    await screen.findByRole("heading", { name: "Журнал аудита", level: 2 });
  });

  it("changes the password: the repeat must match, the panel checks the current one, the fields are cleared", async () => {
    const panel = fakePanel(nodesPanel("read_only", {
      ...quiet("read_only"),
      "PUT /api/v1/me/password": [
        { status: 401, body: errorBody("invalid_credentials", "Неверное имя или пароль.", "Wrong username or password.") },
        { status: 204 },
      ],
    }));
    render(<App />);
    await signIn();
    await openSettings();
    const form = await screen.findByRole("form", { name: "Сменить пароль" });
    const fill = (current: string, next: string, again: string) => {
      fireEvent.change(within(form).getByLabelText("Текущий пароль"), { target: { value: current } });
      fireEvent.change(within(form).getByLabelText(/^Новый пароль \(/), { target: { value: next } });
      fireEvent.change(within(form).getByLabelText("Новый пароль ещё раз"), { target: { value: again } });
      fireEvent.click(within(form).getByRole("button", { name: "Сменить пароль" }));
    };
    fill("old password here", "a brand new long password", "a brand new long passwort");
    expect((await within(form).findByRole("alert")).textContent).toContain("Новые пароли не совпадают");
    expect(panel.sent.some((s) => s.method === "PUT")).toBe(false);

    fill("wrong password here", "a brand new long password", "a brand new long password");
    expect((await within(form).findByRole("alert")).textContent).toContain("Неверное имя или пароль.");

    fill("old password here", "a brand new long password", "a brand new long password");
    await screen.findByText(/Пароль изменён/);
    expect(panel.last("PUT", "/api/v1/me/password")?.body).toEqual({
      current_password: "old password here", new_password: "a brand new long password",
    });
    expect(panel.last("PUT", "/api/v1/me/password")?.headers["X-Mimas-CSRF"]).toBe("csrf-full");
    for (const label of ["Текущий пароль", "Новый пароль ещё раз"]) {
      expect((within(form).getByLabelText(label) as HTMLInputElement).value).toBe("");
    }
    expect((within(form).getByLabelText(/^Новый пароль \(/) as HTMLInputElement).value).toBe("");
  });

  it("shows the TOTP state, warns when few recovery codes are left and issues new ones after a confirmation", async () => {
    const panel = fakePanel(nodesPanel("read_only", {
      ...quiet("read_only"),
      "GET /api/v1/me/totp": [
        { status: 200, body: { enabled: true, recovery_codes_left: 2 } },
        { status: 200, body: { enabled: true, recovery_codes_left: 10 } },
      ],
      "POST /api/v1/me/recovery-codes": [confirmRequired, { status: 201, body: { recovery_codes: ["aaaa-bbbb", "cccc-dddd"] } }],
      "POST /api/v1/sessions/current/confirmation": [confirmed],
    }));
    render(<App />);
    await signIn();
    await openSettings();
    const totp = await screen.findByRole("region", { name: "Вход с кодом TOTP" });
    await within(totp).findByText(/TOTP включён/);
    expect(within(totp).getByText(/Осталось кодов восстановления: 2/)).toBeTruthy();
    expect(within(totp).getByText(/Кодов восстановления осталось мало/)).toBeTruthy();

    fireEvent.click(within(totp).getByRole("button", { name: "Выдать новые коды восстановления" }));
    await confirmWithCode();
    const codes = await within(totp).findByRole("list", { name: "Новые коды восстановления" });
    expect(within(codes).getAllByRole("listitem").map((li) => li.textContent)).toEqual(["aaaa-bbbb", "cccc-dddd"]);
    expect(within(totp).getByText(/Старые коды больше не работают/)).toBeTruthy();
    expect(panel.sent.filter((s) => s.method === "POST" && s.path === "/api/v1/me/recovery-codes")).toHaveLength(2);
    expect(panel.last("POST", "/api/v1/sessions/current/confirmation")?.body).toEqual({ code: "123456" });
    await within(totp).findByText(/Осталось кодов восстановления: 10/);
    fireEvent.click(within(totp).getByRole("button", { name: "Коды сохранены" }));
    expect(within(totp).queryByRole("list", { name: "Новые коды восстановления" })).toBeNull();
  });

  it("binds another authenticator app: the new key is shown once, the old one works until the code is confirmed", async () => {
    const panel = fakePanel(nodesPanel("operator", {
      ...quiet("operator"),
      "POST /api/v1/me/totp/enrollment": [confirmRequired, { status: 201, body: {
        secret: "JBSWY3DPEHPK3PXP", otpauth_uri: "otpauth://totp/Mimas:admin?secret=JBSWY3DPEHPK3PXP&issuer=Mimas",
        expires_at: "2026-12-08T09:10:00Z" } }],
      "POST /api/v1/sessions/current/confirmation": [confirmed],
      "POST /api/v1/me/totp/enrollment/confirm": [
        { status: 400, body: errorBody("invalid_code", "Код не подошёл.", "The code is wrong.") },
        { status: 201, body: { recovery_codes: ["eeee-ffff"], stage: "full" } },
      ],
    }));
    render(<App />);
    await signIn();
    await openSettings();
    const totp = await screen.findByRole("region", { name: "Вход с кодом TOTP" });
    await within(totp).findByText(/TOTP включён/);
    fireEvent.click(within(totp).getByRole("button", { name: "Привязать другое приложение" }));
    await confirmWithCode();
    await within(totp).findByText("JBSWY3DPEHPK3PXP");
    expect(within(totp).getByRole("img", { name: "QR-код для приложения-аутентификатора" })).toBeTruthy();
    expect(within(totp).getByText(/Прежнее приложение работает, пока новый код не подтверждён/)).toBeTruthy();

    const code = within(totp).getByLabelText("Код из нового приложения (6 цифр)");
    fireEvent.change(code, { target: { value: "000000" } });
    fireEvent.click(within(totp).getByRole("button", { name: "Подтвердить новое приложение" }));
    expect((await within(totp).findByRole("alert")).textContent).toContain("Код не подошёл.");
    fireEvent.change(code, { target: { value: " 654321 " } });
    fireEvent.click(within(totp).getByRole("button", { name: "Подтвердить новое приложение" }));
    const codes = await within(totp).findByRole("list", { name: "Новые коды восстановления" });
    expect(within(codes).getByText("eeee-ffff")).toBeTruthy();
    expect(within(totp).getByText(/Другие сессии этой учётной записи завершены/)).toBeTruthy();
    expect(within(totp).queryByText("JBSWY3DPEHPK3PXP")).toBeNull();
    expect(panel.last("POST", "/api/v1/me/totp/enrollment/confirm")?.body).toEqual({ code: "654321" });
  });

  it("cancelling the binding forgets the shown key and sends nothing more", async () => {
    const panel = fakePanel(nodesPanel("operator", {
      ...quiet("operator"),
      "POST /api/v1/me/totp/enrollment": [{ status: 201, body: {
        secret: "JBSWY3DPEHPK3PXP", otpauth_uri: "otpauth://totp/Mimas:admin?secret=JBSWY3DPEHPK3PXP", expires_at: "2026-12-08T09:10:00Z" } }],
    }));
    render(<App />);
    await signIn();
    await openSettings();
    const totp = await screen.findByRole("region", { name: "Вход с кодом TOTP" });
    fireEvent.click(await within(totp).findByRole("button", { name: "Привязать другое приложение" }));
    await within(totp).findByText("JBSWY3DPEHPK3PXP");
    fireEvent.click(within(totp).getByRole("button", { name: "Отменить привязку" }));
    expect(within(totp).queryByText("JBSWY3DPEHPK3PXP")).toBeNull();
    expect(panel.sent.some((s) => s.path === "/api/v1/me/totp/enrollment/confirm")).toBe(false);
  });
});

const account = (over: Record<string, unknown>) => ({
  id: "22222222-2222-4222-8222-222222222222", username: "alice", role: "operator", created_at: "2026-12-01T09:00:00Z",
  disabled_at: null, ...over,
});
const accounts = (list: unknown[]): Reply => ({ status: 200, body: { admins: list } });
const mine = account({ id: me.admin_id, username: "admin", role: "administrator" });
const alice = account({});
const bob = account({ id: "33333333-3333-4333-8333-333333333333", username: "bob", role: "read_only", disabled_at: "2026-12-05T09:00:00Z" });

describe("settings: accounts and roles", () => {
  it("lists the accounts with roles and states in words and marks the caller's own", async () => {
    fakePanel(nodesPanel("administrator", { ...quiet("administrator"), "GET /api/v1/admins": [accounts([mine, alice, bob])] }));
    render(<App />);
    await signIn();
    await openSettings("Учётные записи");
    const table = await screen.findByRole("table", { name: "Учётные записи" });
    const cells = (name: string) =>
      within(within(table).getByRole("button", { name }).closest("tr")!).getAllByRole("cell").map((c) => c.textContent);
    expect(cells("admin")).toEqual(expect.arrayContaining(["Администратор", "Активна"]));
    expect(cells("admin").join(" ")).toContain("это вы");
    expect(cells("alice")).toEqual(expect.arrayContaining(["Оператор", "Активна"]));
    expect(cells("bob")).toContain("Только чтение");
    expect(cells("bob").join(" ")).toMatch(/Отключена/);
  });

  it("creates an account after a confirmation and forgets the password at once", async () => {
    const panel = fakePanel(nodesPanel("administrator", {
      ...quiet("administrator"),
      "GET /api/v1/admins": [accounts([mine]), accounts([mine, account({ username: "carol", role: "read_only" })])],
      "POST /api/v1/admins": [confirmRequired, { status: 201, body: { id: "4", username: "carol", role: "read_only" } }],
      "POST /api/v1/sessions/current/confirmation": [confirmed],
    }));
    render(<App />);
    await signIn();
    await openSettings("Учётные записи");
    const form = await screen.findByRole("form", { name: "Новая учётная запись" });
    expect((within(form).getByLabelText("Роль") as HTMLSelectElement).value).toBe("read_only");
    fireEvent.change(within(form).getByLabelText(/^Имя/), { target: { value: " carol " } });
    fireEvent.change(within(form).getByLabelText(/^Начальный пароль/), { target: { value: "carol's initial password" } });
    fireEvent.click(within(form).getByRole("button", { name: "Создать учётную запись" }));
    await confirmWithCode();
    await screen.findByText(/Учётная запись carol создана/);
    expect(panel.last("POST", "/api/v1/admins")?.body).toEqual({ username: "carol", password: "carol's initial password", role: "read_only" });
    expect((within(form).getByLabelText(/^Начальный пароль/) as HTMLInputElement).value).toBe("");
    const table = screen.getByRole("table", { name: "Учётные записи" });
    await within(table).findByRole("button", { name: "carol" });
  });

  it("changes the role of another account and disables it, each after a confirmation; the panel's refusal is shown", async () => {
    const panel = fakePanel(nodesPanel("administrator", {
      ...quiet("administrator"),
      "GET /api/v1/admins": [accounts([mine, alice])],
      [`PATCH /api/v1/admins/${alice.id}`]: [
        confirmRequired, { status: 204 }, { status: 204 },
        { status: 409, body: errorBody("last_administrator", "Последнего администратора нельзя отключить.", "The last administrator.") },
      ],
      "POST /api/v1/sessions/current/confirmation": [confirmed],
    }));
    render(<App />);
    await signIn();
    await openSettings("Учётные записи");
    fireEvent.click(await screen.findByRole("button", { name: "alice" }));
    const card = await screen.findByRole("region", { name: "Учётная запись alice" });
    expect(within(card).queryByText(/это ваша учётная запись/i)).toBeNull();
    fireEvent.change(within(card).getByLabelText("Роль"), { target: { value: "administrator" } });
    fireEvent.click(within(card).getByRole("button", { name: "Сменить роль" }));
    await confirmWithCode();
    await screen.findByText(/Изменено\. Сессии этой учётной записи завершены/);
    const patches = () => panel.sent.filter((s) => s.method === "PATCH").map((s) => s.body);
    expect(patches()).toEqual([{ role: "administrator" }, { role: "administrator" }]);

    fireEvent.click(await screen.findByRole("button", { name: "alice" }));
    const again = await screen.findByRole("region", { name: "Учётная запись alice" });
    fireEvent.click(within(again).getByRole("button", { name: "Отключить учётную запись" }));
    await waitFor(() => expect(patches()).toHaveLength(3));
    expect(patches()[2]).toEqual({ disabled: true });

    fireEvent.click(await screen.findByRole("button", { name: "alice" }));
    const third = await screen.findByRole("region", { name: "Учётная запись alice" });
    fireEvent.click(within(third).getByRole("button", { name: "Отключить учётную запись" }));
    expect((await within(third).findByRole("alert")).textContent).toContain("Последнего администратора нельзя отключить.");
  });

  it("a disabled account offers to enable it", async () => {
    const panel = fakePanel(nodesPanel("administrator", {
      ...quiet("administrator"),
      "GET /api/v1/admins": [accounts([mine, bob])],
      [`PATCH /api/v1/admins/${bob.id}`]: [{ status: 204 }],
    }));
    render(<App />);
    await signIn();
    await openSettings("Учётные записи");
    fireEvent.click(await screen.findByRole("button", { name: "bob" }));
    const card = await screen.findByRole("region", { name: "Учётная запись bob" });
    expect(within(card).queryByRole("button", { name: "Отключить учётную запись" })).toBeNull();
    fireEvent.click(within(card).getByRole("button", { name: "Включить учётную запись" }));
    await screen.findByText(/Изменено/);
    expect(panel.last("PATCH", `/api/v1/admins/${bob.id}`)?.body).toEqual({ disabled: false });
  });

  it("changing one's own account warns first and then signs out, because the panel ends its sessions", async () => {
    fakePanel(nodesPanel("administrator", {
      ...quiet("administrator"),
      "GET /api/v1/admins": [accounts([mine, alice])],
      [`PATCH /api/v1/admins/${me.admin_id}`]: [{ status: 204 }],
      "DELETE /api/v1/sessions/current": [{ status: 401, body: errorBody("unauthenticated", "Нужен вход.", "Authentication is required.") }],
    }));
    render(<App />);
    await signIn();
    await openSettings("Учётные записи");
    fireEvent.click(await screen.findByRole("button", { name: "admin" }));
    const card = await screen.findByRole("region", { name: "Учётная запись admin" });
    expect(within(card).getByText(/Это ваша учётная запись/)).toBeTruthy();
    fireEvent.change(within(card).getByLabelText("Роль"), { target: { value: "operator" } });
    fireEvent.click(within(card).getByRole("button", { name: "Сменить роль" }));
    await screen.findByRole("heading", { name: "Вход в Mimas" });
    expect(screen.getByText(/Ваша учётная запись изменена/)).toBeTruthy();
  });

  it("the accounts are not read for other roles", async () => {
    const panel = fakePanel(nodesPanel("operator", quiet("operator")));
    render(<App />);
    await signIn();
    await openSettings();
    await screen.findByText(/TOTP включён/);
    expect(panel.sent.some((s) => s.path.startsWith("/api/v1/admins"))).toBe(false);
  });
});
