// The recovery mode banner (ADR-0024 п. 3, A2 step 8в): after a restore the
// panel hands nothing out to the nodes, and every page says so, with the
// copy it came from and what to do. A failed check is shown, never taken
// for "not in recovery mode".
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import axe from "axe-core";
import { App } from "./App";
import { setCsrf } from "./api";
import { errorBody, fakePanel, nodesPanel, signIn, type Reply } from "./fakePanel";
import { formatTime } from "./ui";

beforeEach(() => {
  window.localStorage.clear();
  window.localStorage.setItem("mimas.lang", "ru");
  setCsrf(null);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const mark = {
  restore_id: "6f1c2b3a-4d5e-4f60-8a7b-9c0d1e2f3a4b",
  backup_sha256: "ab".repeat(32),
  backup_created_at: "2026-12-01T10:00:00Z",
  phase: 1,
  started_at: "2026-12-09T08:00:00Z",
};
const mode = (m: unknown): Reply => ({ status: 200, body: { recovery_mode: m } });
const empty = {
  "GET /api/v1/alerts": [{ status: 200, body: { alerts: [], next_after: null } }],
  "GET /api/v1/nodes": [{ status: 200, body: { nodes: [], ca_fingerprint: "sha256:ab", next_after: null } }],
};

describe("recovery mode banner", () => {
  it("tells every page that the panel hands nothing out, from which copy, and what to do", async () => {
    fakePanel(nodesPanel("read_only", { ...empty, "GET /api/v1/recovery-mode": [mode(mark)] }));
    render(<App />);
    await signIn();
    const banner = await screen.findByRole("region", { name: "Режим восстановления" });
    within(banner).getByText(`Панель восстановлена из копии от ${formatTime("ru", mark.backup_created_at)}. ` +
      "Пока режим не снят, она ничего не выдаёт нодам: ни доступ, ни команды, ни регистрацию.");
    within(banner).getByText("Этап 1 из 2: панель собирает сведения от нод.");
    within(banner).getByText(/проведите сверку с нодами и ботом по инструкции восстановления/);
    within(banner).getByText(`Номер восстановления: ${mark.restore_id}`);
    within(banner).getByText(`SHA-256 копии: ${mark.backup_sha256}`);

    const result = await axe.run(document.body, { rules: { "color-contrast": { enabled: false } } });
    expect(result.violations.map((v) => v.id)).toEqual([]);

    // Another section keeps the banner.
    fireEvent.click(screen.getByRole("button", { name: "Ноды" }));
    await screen.findByRole("heading", { name: "Ноды", level: 1 });
    expect(screen.getByRole("region", { name: "Режим восстановления" })).toBeTruthy();
  });

  it("names the second phase", async () => {
    fakePanel(nodesPanel("administrator", { ...empty, "GET /api/v1/recovery-mode": [mode({ ...mark, phase: 2 })] }));
    render(<App />);
    await signIn();
    const banner = await screen.findByRole("region", { name: "Режим восстановления" });
    within(banner).getByText("Этап 2 из 2: новая эпоха принята, идёт сверка.");
  });

  it("shows nothing when the panel is not in recovery mode", async () => {
    const panel = fakePanel(nodesPanel("administrator", { ...empty, "GET /api/v1/recovery-mode": [mode(null)] }));
    render(<App />);
    await signIn();
    await screen.findByRole("heading", { name: "Дашборд", level: 1 });
    await vi.waitFor(() => expect(panel.last("GET", "/api/v1/recovery-mode")).toBeTruthy());
    await screen.findByText("Сейчас ничего не требует внимания.");
    expect(screen.queryByRole("region", { name: "Режим восстановления" })).toBeNull();
    expect(screen.queryByText(/режим восстановления/i)).toBeNull();
  });

  it("says so when the check failed, instead of hiding the mode", async () => {
    fakePanel(nodesPanel("administrator", {
      ...empty,
      "GET /api/v1/recovery-mode": [{ status: 500, body: errorBody("internal", "Внутренняя ошибка.", "Internal error.") }],
    }));
    render(<App />);
    await signIn();
    await screen.findByText("Не удалось проверить, стоит ли панель в режиме восстановления.");
    expect(screen.queryByRole("region", { name: "Режим восстановления" })).toBeNull();
  });
});
