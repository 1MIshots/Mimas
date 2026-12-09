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

// A2 step 9в-2: what the nodes reported after the restore (ADR-0024 п. 3,
// п. 4). The banner counts the nodes that reported and names the highest
// known epoch, which the new epoch must exceed; a node's card shows its own
// evidence, or that it has not reported yet.
const cert = { serial: "0a1b", not_after: "2027-12-01T00:00:00Z" };
const eu1 = {
  id: "11111111-1111-4111-8111-111111111111", name: "eu-1", created_at: "2026-12-01T00:00:00Z", online: true,
  last_seen_at: "2026-12-09T09:00:00Z", agent_version: "0.1.0", protocol_version: 1, certificate: cert,
};
const eu2 = { ...eu1, id: "22222222-2222-4222-8222-222222222222", name: "eu-2", online: false };
const reported = {
  control_epoch: 4, command_seq: 12, usage_counter_epoch: 2, usage_seq: 30, reported_at: "2026-12-09T09:00:00Z",
  access_states: [{ instance: "xray", version: 7, hash: "c".repeat(64) }, { instance: "xray-2", version: 0 }],
};
const evidence = {
  restore_id: mark.restore_id, panel_epoch: 1, max_epoch: 4, nodes_total: 2, nodes_reported: 1,
  nodes: [{ node_id: eu1.id, name: "eu-1", evidence: reported }, { node_id: eu2.id, name: "eu-2", evidence: null }],
};
const withEvidence = (e: unknown): Reply => ({ status: 200, body: { recovery_mode: mark, evidence: e } });
const card = (node: typeof eu1, e: unknown) => ({
  ...empty,
  "GET /api/v1/nodes": [{ status: 200, body: { nodes: [eu1, eu2], ca_fingerprint: "sha256:ab", next_after: null } }],
  "GET /api/v1/recovery-mode": [withEvidence(e)],
  [`GET /api/v1/nodes/${node.id}/commands`]: [{ status: 200, body: { commands: [], next_after: null } }],
  [`GET /api/v1/nodes/${node.id}/access`]: [{ status: 200, body: { instances: [], next_after: null } }],
});
async function openCard(name: string) {
  fireEvent.click(within(await screen.findByRole("navigation", { name: "Разделы" })).getByRole("button", { name: "Ноды" }));
  const table = await screen.findByRole("table", { name: "Ноды" });
  fireEvent.click(await within(table).findByRole("button", { name }));
  await screen.findByRole("heading", { name, level: 1 });
}

describe("node evidence after a restore", () => {
  it("counts the nodes that reported, names the highest epoch and the silent nodes", async () => {
    fakePanel(nodesPanel("read_only", { ...empty, "GET /api/v1/recovery-mode": [withEvidence(evidence)] }));
    render(<App />);
    await signIn();
    const banner = await screen.findByRole("region", { name: "Режим восстановления" });
    within(banner).getByText("Сведения прислали 1 из 2 нод.");
    within(banner).getByText("Наибольшая известная эпоха: 4 (у восстановленной копии: 1). Новая эпоха должна быть больше этого числа.");
    within(banner).getByText("Ещё не прислали: eu-2.");
    const result = await axe.run(document.body, { rules: { "color-contrast": { enabled: false } } });
    expect(result.violations.map((v) => v.id)).toEqual([]);
  });

  it("names at most ten silent nodes", async () => {
    const many = Array.from({ length: 12 }, (_, i) => ({ node_id: `n${i}`, name: `node-${String(i).padStart(2, "0")}`, evidence: null }));
    fakePanel(nodesPanel("read_only", {
      ...empty,
      "GET /api/v1/recovery-mode": [withEvidence({ ...evidence, nodes_total: 12, nodes_reported: 0, max_epoch: 1, nodes: many })],
    }));
    render(<App />);
    await signIn();
    const banner = await screen.findByRole("region", { name: "Режим восстановления" });
    within(banner).getByText("Сведения прислали 0 из 12 нод.");
    within(banner).getByText(`Ещё не прислали: ${many.slice(0, 10).map((n) => n.name).join(", ")} и ещё 2.`);
  });

  it("says nothing of silent nodes when every node reported", async () => {
    fakePanel(nodesPanel("read_only", {
      ...empty,
      "GET /api/v1/recovery-mode": [withEvidence({ ...evidence, nodes_total: 1, nodes_reported: 1, nodes: [evidence.nodes[0]] })],
    }));
    render(<App />);
    await signIn();
    const banner = await screen.findByRole("region", { name: "Режим восстановления" });
    within(banner).getByText("Сведения прислали 1 из 1 нод.");
    expect(within(banner).queryByText(/Ещё не прислали/)).toBeNull();
  });

  it("shows a node's own evidence on its card", async () => {
    fakePanel(nodesPanel("read_only", card(eu1, evidence)));
    render(<App />);
    await signIn();
    await openCard("eu-1");
    const region = await screen.findByRole("region", { name: "Сведения после восстановления" });
    await within(region).findByText("4");
    within(region).getByText("№ 12");
    within(region).getByText("эпоха счётчиков 2, пакет № 30");
    within(region).getByText(formatTime("ru", reported.reported_at));
    const rows = within(region).getAllByRole("row").slice(1).map((r) => within(r).getAllByRole("cell").map((c) => c.textContent));
    expect(rows).toEqual([["xray", "7", "c".repeat(64)], ["xray-2", "ещё нет", "—"]]);
    const result = await axe.run(document.body, { rules: { "color-contrast": { enabled: false } } });
    expect(result.violations.map((v) => v.id)).toEqual([]);
  });

  it("says on the card that a node has not reported yet", async () => {
    fakePanel(nodesPanel("read_only", card(eu2, evidence)));
    render(<App />);
    await signIn();
    await openCard("eu-2");
    const region = await screen.findByRole("region", { name: "Сведения после восстановления" });
    await within(region).findByText("Нода ещё не прислала сведения после восстановления.");
  });

  it("says on the card that a node is beyond the listed ones", async () => {
    fakePanel(nodesPanel("read_only", card(eu2, { ...evidence, nodes: [evidence.nodes[0]] })));
    render(<App />);
    await signIn();
    await openCard("eu-2");
    const region = await screen.findByRole("region", { name: "Сведения после восстановления" });
    await within(region).findByText("Этой ноды нет в списке сведений: панель показывает первые 1024 ноды.");
  });

  it("shows no evidence section outside recovery mode, nor with a panel that sends none", async () => {
    fakePanel(nodesPanel("read_only", { ...card(eu1, null), "GET /api/v1/recovery-mode": [{ status: 200, body: { recovery_mode: null, evidence: null } }] }));
    render(<App />);
    await signIn();
    await openCard("eu-1");
    await screen.findByRole("region", { name: "Очередь команд" });
    expect(screen.queryByRole("region", { name: "Сведения после восстановления" })).toBeNull();
    cleanup();

    // A panel before step 9в sends the mark without the evidence field.
    fakePanel(nodesPanel("read_only", { ...card(eu1, null), "GET /api/v1/recovery-mode": [mode(mark)] }));
    render(<App />);
    await signIn();
    const banner = await screen.findByRole("region", { name: "Режим восстановления" });
    expect(within(banner).queryByText(/Сведения прислали/)).toBeNull();
    await openCard("eu-1");
    await screen.findByRole("region", { name: "Очередь команд" });
    expect(screen.queryByRole("region", { name: "Сведения после восстановления" })).toBeNull();
  });
});

// A2 step 9г-2: in phase 1 an Administrator uploads the EpochAdvance signed
// with mimas-recovery (ADR-0024 п. 4). The banner gives the exact command
// with this restore's values and an epoch above the highest known one; the
// upload asks for a fresh TOTP confirmation, and the banner then shows
// phase 2 at the new epoch. A refusal shows the panel's reason.
const signedFile = '{"advance":"e30=","signature":"c2ln"}\n';
const fingerprint = "f".repeat(64);
const phase1 = withEvidence({ ...evidence, nodes_reported: 1, max_epoch: 4, panel_epoch: 1 });
const phase2: Reply = {
  status: 200,
  body: { recovery_mode: { ...mark, phase: 2 }, evidence: { ...evidence, panel_epoch: 5, max_epoch: 5 } },
};
const confirmRequired: Reply = {
  status: 403, body: errorBody("confirmation_required", "Нужно свежее подтверждение кодом TOTP.", "A fresh TOTP confirmation is required."),
};
const uploadRoutes = (upload: Reply[], modes: Reply[] = [phase1, phase2]) => ({
  ...empty,
  "GET /api/v1/nodes": [{ status: 200, body: { nodes: [], ca_fingerprint: fingerprint, next_after: null } }],
  "GET /api/v1/recovery-mode": modes,
  "POST /api/v1/recovery-mode/epoch-advance": upload,
  "POST /api/v1/sessions/current/confirmation": [{ status: 200, body: { confirmed_until: "2099-01-01T09:05:00Z" } }],
});
function chooseFile(form: HTMLElement, text: string) {
  fireEvent.change(within(form).getByLabelText("Файл EpochAdvance"), { target: { files: [new File([text], "advance.json")] } });
}

describe("epoch advance upload", () => {
  it("gives the signing command, uploads the file after a confirmation and shows phase 2", async () => {
    const panel = fakePanel(nodesPanel("administrator", uploadRoutes([confirmRequired, { status: 200, body: { recovery_mode: { ...mark, phase: 2 }, control_epoch: 5 } }])));
    render(<App />);
    await signIn();
    const form = await screen.findByRole("region", { name: "Повышение эпохи" });
    const command = await within(form).findByText(/mimas-recovery\.exe sign/);
    for (const part of [`-panel-id ${fingerprint}`, `-restore-id ${mark.restore_id}`, `-backup-sha256 ${mark.backup_sha256}`,
      "-from-epoch 1", "-to-epoch 5"]) {
      expect(command.textContent).toContain(part);
    }
    const result = await axe.run(document.body, { rules: { "color-contrast": { enabled: false } } });
    expect(result.violations.map((v) => v.id)).toEqual([]);

    chooseFile(form, signedFile);
    fireEvent.click(within(form).getByRole("button", { name: "Загрузить" }));
    const box = await screen.findByRole("region", { name: "Подтвердите действие" });
    fireEvent.change(within(box).getByLabelText(/Код из приложения-аутентификатора/), { target: { value: "123456" } });
    fireEvent.click(within(box).getByRole("button", { name: "Подтвердить и продолжить" }));

    const banner = screen.getByRole("region", { name: "Режим восстановления" });
    await within(banner).findByText("Этап 2 из 2: новая эпоха принята, идёт сверка.");
    within(banner).getByText("Новая эпоха панели: 5.");
    expect(within(banner).queryByText(/Наибольшая известная эпоха/)).toBeNull();
    expect(screen.queryByRole("region", { name: "Повышение эпохи" })).toBeNull();
    expect(panel.last("POST", "/api/v1/recovery-mode/epoch-advance")?.body).toEqual({ epoch_advance: signedFile });
  });

  it("shows the panel's reason when the advance is refused, and keeps the form", async () => {
    fakePanel(nodesPanel("administrator", uploadRoutes([{
      status: 409, body: errorBody("epoch_advance_refused", "Панель не приняла EpochAdvance; эпоха и этап не изменились.",
        "The panel refused the EpochAdvance; the epoch and the phase did not change."),
    }], [phase1])));
    render(<App />);
    await signIn();
    const form = await screen.findByRole("region", { name: "Повышение эпохи" });
    chooseFile(form, signedFile);
    fireEvent.click(within(form).getByRole("button", { name: "Загрузить" }));
    await within(form).findByText("Панель не приняла EpochAdvance; эпоха и этап не изменились.");
    expect(screen.getByRole("region", { name: "Повышение эпохи" })).toBeTruthy();
  });

  it("asks for a file and refuses one too large before sending anything", async () => {
    const panel = fakePanel(nodesPanel("administrator", uploadRoutes([], [phase1])));
    render(<App />);
    await signIn();
    const form = await screen.findByRole("region", { name: "Повышение эпохи" });
    await within(form).findByText(/mimas-recovery\.exe sign/);
    fireEvent.click(within(form).getByRole("button", { name: "Загрузить" }));
    await within(form).findByText("Выберите файл, который записала mimas-recovery sign.");
    chooseFile(form, "x".repeat(4097));
    fireEvent.click(within(form).getByRole("button", { name: "Загрузить" }));
    await within(form).findByText("Файл больше 4096 байт: это не EpochAdvance.");
    expect(panel.last("POST", "/api/v1/recovery-mode/epoch-advance")).toBeUndefined();
  });

  it("is only for an Administrator, and only in phase 1", async () => {
    for (const role of ["operator", "read_only"]) {
      fakePanel(nodesPanel(role, uploadRoutes([], [phase1])));
      render(<App />);
      await signIn();
      const banner = await screen.findByRole("region", { name: "Режим восстановления" });
      await within(banner).findByText(/Сведения прислали/);
      expect(screen.queryByRole("region", { name: "Повышение эпохи" })).toBeNull();
      cleanup();
    }
    fakePanel(nodesPanel("administrator", uploadRoutes([], [phase2])));
    render(<App />);
    await signIn();
    const banner = await screen.findByRole("region", { name: "Режим восстановления" });
    await within(banner).findByText("Новая эпоха панели: 5.");
    expect(screen.queryByRole("region", { name: "Повышение эпохи" })).toBeNull();
  });
});

// A2 step 9е-3: the owner's bot does not reconcile its rights, so an
// Administrator does it here (ADR-0024 п. 7, п. 7а). The banner opens the
// list of unreconciled rights; each right is confirmed on its own, at the
// version shown and with a reason, after a fresh TOTP confirmation. Every
// role sees the list; only an Administrator gets the buttons. There is no
// "confirm all".
const r1 = { id: "aaaaaaaa-0000-4000-8000-000000000001", integration: "billing", external_id: "R1", user_handle: "alice", version: 3, state: "active" };
const r2 = { id: "aaaaaaaa-0000-4000-8000-000000000002", integration: "crm", external_id: "C1", user_handle: "bob", version: 1, state: "suspended" };
const pending = (rights: unknown[], next: string | null = null): Reply =>
  ({ status: 200, body: { rights, unreconciled: rights.length, next_after: next } });
const handRoutes = (lists: Reply[], confirms: Reply[] = []) => ({
  ...empty,
  "GET /api/v1/recovery-mode": [phase2],
  "GET /api/v1/recovery-mode/rights": lists,
  [`POST /api/v1/recovery-mode/rights/${r1.id}/confirm`]: confirms,
  "POST /api/v1/sessions/current/confirmation": [{ status: 200, body: { confirmed_until: "2099-01-01T09:05:00Z" } }],
});
async function openRights() {
  const banner = await screen.findByRole("region", { name: "Режим восстановления" });
  fireEvent.click(await within(banner).findByRole("button", { name: "Показать права для сверки" }));
  return screen.findByRole("region", { name: "Сверка прав" });
}

describe("rights confirmed by hand", () => {
  it("lists the unreconciled rights and confirms one with a reason after a confirmation", async () => {
    const panel = fakePanel(nodesPanel("administrator", handRoutes([pending([r1, r2]), pending([r2])],
      [confirmRequired, { status: 200, body: { confirmed: true, already: false } }])));
    render(<App />);
    await signIn();
    const region = await openRights();
    await within(region).findByText("Не сверено прав: 2.");
    const table = within(region).getByRole("table", { name: "Несверенные права" });
    within(table).getByText("billing");
    within(table).getByText("Приостановлено");
    expect(within(region).queryByRole("button", { name: /все/i })).toBeNull();
    const result = await axe.run(document.body, { rules: { "color-contrast": { enabled: false } } });
    expect(result.violations.map((v) => v.id)).toEqual([]);

    fireEvent.click(within(table).getByRole("button", { name: "Подтвердить право billing/R1" }));
    const form = await within(region).findByRole("form", { name: "Подтверждение права billing/R1" });
    within(form).getByText(/версия 3, состояние «Действует»/);
    fireEvent.click(within(form).getByRole("button", { name: "Подтвердить право" }));
    await within(form).findByText("Укажите причину: почему право верное.");
    expect(panel.last("POST", `/api/v1/recovery-mode/rights/${r1.id}/confirm`)).toBeUndefined();

    fireEvent.change(within(form).getByLabelText("Причина"), { target: { value: "checked in the bot's panel" } });
    fireEvent.click(within(form).getByRole("button", { name: "Подтвердить право" }));
    const box = await screen.findByRole("region", { name: "Подтвердите действие" });
    fireEvent.change(within(box).getByLabelText(/Код из приложения-аутентификатора/), { target: { value: "123456" } });
    fireEvent.click(within(box).getByRole("button", { name: "Подтвердить и продолжить" }));

    await within(region).findByText("Право billing/R1 подтверждено.");
    await within(region).findByText("Не сверено прав: 1.");
    expect(within(region).queryByRole("form", { name: /Подтверждение права/ })).toBeNull();
    expect(panel.last("POST", `/api/v1/recovery-mode/rights/${r1.id}/confirm`)?.body).toEqual({ version: 3, reason: "checked in the bot's panel" });
  });

  it("shows the panel's refusal and keeps the form", async () => {
    fakePanel(nodesPanel("administrator", handRoutes([pending([r1])], [{
      status: 409, body: errorBody("conflict", "Состояние изменилось или не позволяет это действие.", "The state changed or does not allow this action."),
    }])));
    render(<App />);
    await signIn();
    const region = await openRights();
    fireEvent.click(await within(region).findByRole("button", { name: "Подтвердить право billing/R1" }));
    const form = await within(region).findByRole("form", { name: "Подтверждение права billing/R1" });
    fireEvent.change(within(form).getByLabelText("Причина"), { target: { value: "checked" } });
    fireEvent.click(within(form).getByRole("button", { name: "Подтвердить право" }));
    await within(form).findByText("Состояние изменилось или не позволяет это действие.");
    expect(within(region).queryByText(/подтверждено\./)).toBeNull();
  });

  it("refuses a reason over 500 characters before sending", async () => {
    const panel = fakePanel(nodesPanel("administrator", handRoutes([pending([r1])])));
    render(<App />);
    await signIn();
    const region = await openRights();
    fireEvent.click(await within(region).findByRole("button", { name: "Подтвердить право billing/R1" }));
    const form = await within(region).findByRole("form", { name: "Подтверждение права billing/R1" });
    fireEvent.change(within(form).getByLabelText("Причина"), { target: { value: "x".repeat(501) } });
    fireEvent.click(within(form).getByRole("button", { name: "Подтвердить право" }));
    await within(form).findByText("Причина длиннее 500 символов.");
    expect(panel.last("POST", `/api/v1/recovery-mode/rights/${r1.id}/confirm`)).toBeUndefined();
  });

  it("shows the list to every role, the buttons only to an Administrator", async () => {
    for (const role of ["operator", "read_only"]) {
      fakePanel(nodesPanel(role, handRoutes([pending([r1, r2])])));
      render(<App />);
      await signIn();
      const region = await openRights();
      await within(region).findByText("Не сверено прав: 2.");
      expect(within(region).queryByRole("button", { name: /Подтвердить право/ })).toBeNull();
      cleanup();
    }
  });

  it("reads the next page, and says when nothing is left", async () => {
    const panel = fakePanel(nodesPanel("administrator", {
      ...handRoutes([]),
      "GET /api/v1/recovery-mode/rights?limit=100": [{ status: 200, body: { rights: [r1], unreconciled: 2, next_after: r1.id } }],
      [`GET /api/v1/recovery-mode/rights?limit=100&after=${r1.id}`]: [pending([r2])],
    }));
    render(<App />);
    await signIn();
    const region = await openRights();
    fireEvent.click(await within(region).findByRole("button", { name: "Показать ещё" }));
    await within(region).findByText("crm");
    expect(panel.last("GET", `/api/v1/recovery-mode/rights?limit=100&after=${r1.id}`)).toBeTruthy();
    cleanup();

    fakePanel(nodesPanel("administrator", handRoutes([pending([])])));
    render(<App />);
    await signIn();
    const done = await openRights();
    await within(done).findByText("Все неотозванные права сверены в этом восстановлении.");
    expect(within(done).queryByRole("table")).toBeNull();
  });
});
