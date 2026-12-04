import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { App } from "./App";
import { setCsrf } from "./api";
import { admin, errorBody, fakePanel, unauthenticated } from "./fakePanel";

function type(label: RegExp | string, value: string) {
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
}

async function signIn() {
  await screen.findByRole("heading", { name: "Вход в Mimas" });
  type("Имя", "admin");
  type("Пароль", "a long enough password");
  fireEvent.click(screen.getByRole("button", { name: "Войти" }));
}

beforeEach(() => {
  window.localStorage.clear();
  window.localStorage.setItem("mimas.lang", "ru");
  setCsrf(null);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("signing in", () => {
  it("password, then the TOTP code, then the shell; each change carries the session's CSRF token", async () => {
    const panel = fakePanel({
      "GET /api/v1/whoami": [unauthenticated, { status: 200, body: admin }],
      "POST /api/v1/sessions": [{ status: 201, body: { csrf_token: "csrf-1", role: "administrator", stage: "second_factor" } }],
      "POST /api/v1/sessions/current/second-factor": [{ status: 201, body: { csrf_token: "csrf-2", role: "administrator", stage: "full" } }],
      "DELETE /api/v1/sessions/current": [{ status: 204 }],
    });
    render(<App />);
    await signIn();
    await screen.findByRole("heading", { name: "Второй шаг входа" });
    const login = panel.last("POST", "/api/v1/sessions")!;
    expect(login.body).toEqual({ username: "admin", password: "a long enough password", web: true });
    expect(login.headers["X-Mimas-CSRF"]).toBeUndefined();

    type(/Код из приложения/, "123456");
    fireEvent.click(screen.getByRole("button", { name: "Подтвердить" }));
    await screen.findByText("admin");
    expect(screen.getByText("Администратор")).toBeTruthy();
    const second = panel.last("POST", "/api/v1/sessions/current/second-factor")!;
    expect(second.headers["X-Mimas-CSRF"]).toBe("csrf-1");
    expect(second.body).toEqual({ code: "123456" });
    // Reads carry no CSRF token.
    expect(panel.last("GET", "/api/v1/whoami")!.headers["X-Mimas-CSRF"]).toBeUndefined();

    fireEvent.click(screen.getByRole("button", { name: "Выйти" }));
    await screen.findByRole("heading", { name: "Вход в Mimas" });
    expect(panel.last("DELETE", "/api/v1/sessions/current")!.headers["X-Mimas-CSRF"]).toBe("csrf-2");
  });

  it("a recovery code instead of the TOTP code leads to a new seed", async () => {
    const panel = fakePanel({
      "GET /api/v1/whoami": [unauthenticated],
      "POST /api/v1/sessions": [{ status: 201, body: { csrf_token: "csrf-1", role: "administrator", stage: "second_factor" } }],
      "POST /api/v1/sessions/current/second-factor": [{ status: 201, body: { csrf_token: "csrf-r", role: "administrator", stage: "recovery" } }],
      "POST /api/v1/me/totp/enrollment": [{ status: 201, body: { secret: "JBSWY3DPEHPK3PXP", otpauth_uri: "otpauth://totp/Mimas:admin?secret=JBSWY3DPEHPK3PXP" } }],
    });
    render(<App />);
    await signIn();
    await screen.findByRole("heading", { name: "Второй шаг входа" });
    fireEvent.click(screen.getByRole("button", { name: /ввести код восстановления/ }));
    type("Код восстановления", " abcd-efgh-ijkl-mnop ");
    fireEvent.click(screen.getByRole("button", { name: "Подтвердить" }));
    await screen.findByRole("heading", { name: "Включите вход с кодом TOTP" });
    expect(panel.last("POST", "/api/v1/sessions/current/second-factor")!.body).toEqual({ recovery_code: "abcd-efgh-ijkl-mnop" });
    expect(panel.last("POST", "/api/v1/me/totp/enrollment")!.headers["X-Mimas-CSRF"]).toBe("csrf-r");
  });

  it("an account without TOTP turns it on, sees the recovery codes once, then the shell", async () => {
    const panel = fakePanel({
      "GET /api/v1/whoami": [unauthenticated, { status: 200, body: admin }],
      "POST /api/v1/sessions": [{ status: 201, body: { csrf_token: "csrf-e", role: "administrator", stage: "enrollment" } }],
      "POST /api/v1/me/totp/enrollment": [{ status: 201, body: { secret: "JBSWY3DPEHPK3PXP", otpauth_uri: "otpauth://totp/Mimas:admin?secret=JBSWY3DPEHPK3PXP" } }],
      "POST /api/v1/me/totp/enrollment/confirm": [{ status: 201, body: { recovery_codes: ["aaaa-bbbb-cccc-dddd", "eeee-ffff-gggg-hhhh"], stage: "full", csrf_token: "csrf-f" } }],
    });
    render(<App />);
    await signIn();
    await screen.findByRole("heading", { name: "Включите вход с кодом TOTP" });
    const qr = await screen.findByRole("img", { name: "QR-код для приложения-аутентификатора" });
    expect(qr.getAttribute("src")).toMatch(/^data:image\//);
    expect(screen.getByText("JBSWY3DPEHPK3PXP")).toBeTruthy();
    type(/Код из приложения/, "654321");
    fireEvent.click(screen.getByRole("button", { name: "Включить TOTP" }));
    await screen.findByRole("heading", { name: "Коды восстановления" });
    expect(panel.last("POST", "/api/v1/me/totp/enrollment/confirm")!.headers["X-Mimas-CSRF"]).toBe("csrf-e");
    expect(screen.getByText("aaaa-bbbb-cccc-dddd")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Я сохранил коды" }));
    await screen.findByText("admin");
  });

  it("shows the panel's own error text in the chosen language, with the wait of a 429", async () => {
    fakePanel({
      "GET /api/v1/whoami": [unauthenticated],
      "POST /api/v1/sessions": [
        { status: 401, body: errorBody("invalid_credentials", "Неверное имя или пароль.", "Invalid username or password.") },
        { status: 429, body: errorBody("rate_limited", "Слишком много попыток.", "Too many attempts."), headers: { "Retry-After": "7" } },
      ],
    });
    render(<App />);
    await signIn();
    expect((await screen.findByRole("alert")).textContent).toContain("Неверное имя или пароль.");
    fireEvent.change(screen.getByLabelText("Язык"), { target: { value: "en" } });
    await screen.findByText("Invalid username or password.");
    expect(document.documentElement.lang).toBe("en");
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    await screen.findByText("Too many attempts.");
    expect(screen.getByRole("alert").textContent).toContain("Try again in 7 s.");
  });

  it("a page opened with a live cookie asks to sign in again: the CSRF token lived only in the old page", async () => {
    fakePanel({ "GET /api/v1/whoami": [{ status: 200, body: admin }] });
    render(<App />);
    await screen.findByRole("heading", { name: "Вход в Mimas" });
    expect(screen.getByRole("status").textContent).toContain("Страница была перезагружена");
    expect(window.localStorage.getItem("mimas.csrf")).toBeNull();
    expect(window.sessionStorage.length).toBe(0);
  });

  it("no answer from the panel says to check the tunnel", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => {
      throw new TypeError("Failed to fetch");
    }));
    render(<App />);
    expect((await screen.findByRole("alert")).textContent).toContain("Проверьте SSH-туннель");
  });
});

describe("first start", () => {
  it("creates the administrator with the setup token and returns to sign-in", async () => {
    const panel = fakePanel({
      "GET /api/v1/whoami": [unauthenticated],
      "POST /api/v1/setup": [{ status: 201, body: { id: "1", username: "owner" } }],
    });
    render(<App />);
    fireEvent.click(await screen.findByRole("button", { name: /Первый запуск/ }));
    await screen.findByRole("heading", { name: "Первый запуск" });
    type("Токен установки", " mimas_setup_abc ");
    type("Имя администратора", "owner");
    type(/Пароль/, "a long enough password");
    fireEvent.click(screen.getByRole("button", { name: "Создать администратора" }));
    await screen.findByText(/Администратор создан/);
    expect(panel.last("POST", "/api/v1/setup")!.body).toEqual({
      setup_token: "mimas_setup_abc", username: "owner", password: "a long enough password",
    });
    fireEvent.click(screen.getByRole("button", { name: "Вернуться ко входу" }));
    await screen.findByRole("heading", { name: "Вход в Mimas" });
  });
});

describe("preferences", () => {
  it("keeps the theme and the language", async () => {
    fakePanel({ "GET /api/v1/whoami": [unauthenticated] });
    render(<App />);
    await screen.findByRole("heading", { name: "Вход в Mimas" });
    expect(document.documentElement.dataset.theme).toBe("system");
    fireEvent.change(screen.getByLabelText("Тема"), { target: { value: "dark" } });
    await waitFor(() => expect(document.documentElement.dataset.theme).toBe("dark"));
    expect(window.localStorage.getItem("mimas.theme")).toBe("dark");
    expect(window.localStorage.getItem("mimas.lang")).toBe("ru");
  });
});
