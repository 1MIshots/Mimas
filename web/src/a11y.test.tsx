// Automated accessibility checks of every screen with axe-core (ADR-0022
// п. 8, В13-а). They do not replace the manual check R22 (§14.7). jsdom has
// no layout, so axe cannot measure colour contrast: that rule is off here
// and stays for the manual check.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import axe from "axe-core";
import { App } from "./App";
import { setCsrf } from "./api";
import { admin, errorBody, fakePanel, unauthenticated } from "./fakePanel";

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

  it("the heading of a new screen takes the focus", async () => {
    fakePanel({ "GET /api/v1/whoami": [unauthenticated] });
    render(<App />);
    const heading = await screen.findByRole("heading", { name: "Вход в Mimas" });
    expect(document.activeElement).toBe(heading);
  });
});
