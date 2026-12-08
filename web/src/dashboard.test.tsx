// The Dashboard and the Nodes screens (plan A2 step 6, ТЗ §14.1–14.2):
// only the panel's real data, honest empty states, errors told apart from
// emptiness, no action the role may not take.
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
});

const cert = { serial: "0a1b", issued_at: "2026-12-01T00:00:00Z", not_after: "2027-03-01T00:00:00Z" };
const eu1 = {
  id: "11111111-1111-4111-8111-111111111111", name: "eu-1", created_at: "2026-12-01T00:00:00Z", online: true,
  last_seen_at: "2026-12-04T10:00:00Z", agent_version: "0.1.0", protocol_version: 1, certificate: cert,
};
const eu2 = { ...eu1, id: "22222222-2222-4222-8222-222222222222", name: "eu-2", online: false };
const ru1 = { ...eu1, id: "33333333-3333-4333-8333-333333333333", name: "ru-1", online: false, last_seen_at: null, certificate: null,
  agent_version: "", protocol_version: 0 };
const recovered = {
  id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", code: "admin.recovered", severity: "critical", resource_kind: "admin",
  resource_id: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", state: "open", first_seen_at: "2026-12-04T09:00:00Z",
  last_seen_at: "2026-12-04T09:30:00Z", occurrences: 2, details: { username: "admin" },
  text: { ru: "Доступ учётной записи admin восстановлен с сервера.", en: "Access of the account admin was recovered on the server." },
  next: { ru: "Проверьте, что это сделали вы.", en: "Check that it was you." },
};
const nodes = (list: unknown[], next: string | null = null): Reply => ({
  status: 200, body: { nodes: list, ca_fingerprint: "sha256:ab12cd", next_after: next },
});
const alerts = (list: unknown[]): Reply => ({ status: 200, body: { alerts: list, next_after: null } });

describe("dashboard", () => {
  it("opens first after sign-in, counts the nodes by state in words and lists what needs attention", async () => {
    fakePanel(nodesPanel("administrator", {
      "GET /api/v1/alerts": [alerts([recovered])],
      "GET /api/v1/nodes": [nodes([eu1, eu2, ru1])],
    }));
    render(<App />);
    await signIn();
    await screen.findByRole("heading", { name: "Дашборд", level: 1 });
    const menu = screen.getByRole("navigation", { name: "Разделы" });
    expect(within(menu).getAllByRole("button").map((b) => b.textContent)).toEqual(["Дашборд", "Пользователи", "Ноды", "Настройки"]);

    const attention = await screen.findByRole("region", { name: "Требует внимания" });
    await within(attention).findByText(recovered.text.ru);
    expect(within(attention).getByText("Критично")).toBeTruthy();
    expect(within(attention).getByText(recovered.next.ru)).toBeTruthy();
    expect(within(attention).getByText(/Повторялось: 2/)).toBeTruthy();

    const summary = await screen.findByRole("region", { name: "Ноды" });
    await within(summary).findByText("На связи: 1");
    expect(within(summary).getByText("Нет связи: 1")).toBeTruthy();
    expect(within(summary).getByText("Ждут регистрации: 1")).toBeTruthy();
    expect(within(summary).getByText("Всего нод: 3")).toBeTruthy();
    // States no node is in are not listed as decorative zeros (ТЗ §14.2).
    expect(within(summary).getAllByRole("listitem").map((li) => li.textContent)).toEqual([
      "Всего нод: 3", "На связи: 1", "Нет связи: 1", "Ждут регистрации: 1",
    ]);
  });

  it("an empty panel shows an honest empty state and the next step, not zeros", async () => {
    fakePanel(nodesPanel("operator", {
      "GET /api/v1/alerts": [alerts([])],
      "GET /api/v1/nodes": [nodes([])],
    }));
    render(<App />);
    await signIn();
    await screen.findByText("Сейчас ничего не требует внимания.");
    await screen.findByText("Нод пока нет.");
    expect(screen.queryByText(/: 0$/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Добавить ноду" }));
    await screen.findByRole("heading", { name: "Ноды", level: 1 });
    expect(document.activeElement).toBe(screen.getByLabelText("Имя новой ноды"));
  });

  it("an error is not shown as an empty list", async () => {
    fakePanel(nodesPanel("administrator", {
      "GET /api/v1/alerts": [alerts([])],
      "GET /api/v1/nodes": [{ status: 503, body: errorBody("control_not_configured", "Канал управления нодами не настроен.", "Not configured.") }],
    }));
    render(<App />);
    await signIn();
    const summary = await screen.findByRole("region", { name: "Ноды" });
    expect((await within(summary).findByRole("alert")).textContent).toContain("Канал управления нодами не настроен.");
    expect(within(summary).queryByText("Нод пока нет.")).toBeNull();
  });

  it("counts every page of nodes, not just the first", async () => {
    const panel = fakePanel(nodesPanel("administrator", {
      "GET /api/v1/alerts": [alerts([])],
      "GET /api/v1/nodes?limit=500": [nodes([eu1], "eu-1")],
      "GET /api/v1/nodes?limit=500&after=eu-1": [nodes([eu2, ru1])],
    }));
    render(<App />);
    await signIn();
    const summary = await screen.findByRole("region", { name: "Ноды" });
    await within(summary).findByText("Нет связи: 1");
    expect(within(summary).getByText("На связи: 1")).toBeTruthy();
    expect(panel.last("GET", "/api/v1/nodes?limit=500&after=eu-1")).toBeTruthy();
  });

  it("an Administrator marks an alert as seen with the number of occurrences seen", async () => {
    const panel = fakePanel(nodesPanel("administrator", {
      "GET /api/v1/alerts": [alerts([recovered]), alerts([])],
      "GET /api/v1/nodes": [nodes([])],
      [`POST /api/v1/alerts/${recovered.id}/acknowledge`]: [{ status: 204 }],
    }));
    render(<App />);
    await signIn();
    fireEvent.click(await screen.findByRole("button", { name: "Отметить как просмотренное" }));
    await screen.findByText("Сейчас ничего не требует внимания.");
    const ack = panel.last("POST", `/api/v1/alerts/${recovered.id}/acknowledge`)!;
    expect(ack.body).toEqual({ occurrences: 2 });
    expect(ack.headers["X-Mimas-CSRF"]).toBe("csrf-full");
  });

  it("an alert that occurred again meanwhile stays, with the panel's explanation", async () => {
    fakePanel(nodesPanel("administrator", {
      "GET /api/v1/alerts": [alerts([recovered])],
      "GET /api/v1/nodes": [nodes([])],
      [`POST /api/v1/alerts/${recovered.id}/acknowledge`]: [
        { status: 409, body: errorBody("alert_changed", "Событие повторилось.", "It occurred again.") },
      ],
    }));
    render(<App />);
    await signIn();
    fireEvent.click(await screen.findByRole("button", { name: "Отметить как просмотренное" }));
    expect((await screen.findByRole("alert")).textContent).toContain("Событие повторилось.");
  });

  it("Read-only sees the data but no buttons it may not use", async () => {
    fakePanel(nodesPanel("read_only", {
      "GET /api/v1/alerts": [alerts([recovered])],
      "GET /api/v1/nodes": [nodes([])],
    }));
    render(<App />);
    await signIn();
    await screen.findByText(recovered.text.ru);
    await screen.findByText("Нод пока нет.");
    expect(screen.queryByRole("button", { name: "Отметить как просмотренное" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Добавить ноду" })).toBeNull();
    expect(screen.getByText(/Добавить ноду может Администратор или Оператор/)).toBeTruthy();
  });

  it("an Operator does not get the button to mark alerts as seen: only an Administrator may", async () => {
    fakePanel(nodesPanel("operator", {
      "GET /api/v1/alerts": [alerts([recovered])],
      "GET /api/v1/nodes": [nodes([])],
    }));
    render(<App />);
    await signIn();
    await screen.findByText(recovered.text.ru);
    expect(screen.queryByRole("button", { name: "Отметить как просмотренное" })).toBeNull();
  });
});

const commands = {
  commands: [
    { id: "c1", seq: 1, kind: "ping", state: "applied", created_at: "2026-12-04T09:00:00Z", deadline: "2026-12-04T09:10:00Z",
      delivered_at: "2026-12-04T09:00:01Z", delivery_count: 1, finished_at: "2026-12-04T09:00:02Z", reason: "", blocked_reason: "", resolution: null },
    { id: "c2", seq: 2, kind: "ping", state: "needs_check", created_at: "2026-12-04T09:20:00Z", deadline: "2026-12-04T09:30:00Z",
      delivered_at: "2026-12-04T09:20:01Z", delivery_count: 3, finished_at: null, reason: "deadline passed after delivery",
      blocked_reason: "", resolution: null },
  ],
  next_after: null,
};
const access = {
  instances: [{ engine_instance: "xray-main", seq: 7, hash: "h", applied_seq: 6, applied_at: "2026-12-04T09:00:00Z", in_sync: false, rights: [] }],
  next_after: null,
};

describe("nodes", () => {
  it("lists the nodes with their state in words and opens a card with the state's source, Access State and the queue", async () => {
    fakePanel(nodesPanel("read_only", {
      "GET /api/v1/alerts": [alerts([])],
      "GET /api/v1/nodes": [nodes([eu1, eu2, ru1])],
      [`GET /api/v1/nodes/${eu2.id}/commands`]: [{ status: 200, body: commands }],
      [`GET /api/v1/nodes/${eu2.id}/access`]: [{ status: 200, body: access }],
    }));
    render(<App />);
    await signIn();
    fireEvent.click(within(await screen.findByRole("navigation", { name: "Разделы" })).getByRole("button", { name: "Ноды" }));
    const table = await screen.findByRole("table", { name: "Ноды" });
    await within(table).findByText("eu-1");
    const rows = within(table).getAllByRole("row").slice(1).map((r) => within(r).getAllByRole("cell")[1].textContent);
    expect(rows).toEqual(["На связи", "Нет связи", "Ждёт регистрации"]);
    expect(screen.getByText("sha256:ab12cd")).toBeTruthy();
    expect(screen.queryByLabelText("Имя новой ноды")).toBeNull();

    fireEvent.click(within(table).getByRole("button", { name: "eu-2" }));
    await screen.findByRole("heading", { name: "eu-2", level: 1 });
    expect(screen.getByText("Нет связи")).toBeTruthy();
    expect(screen.getByText(/сигналам агента в канал управления/)).toBeTruthy();
    expect(screen.getByText("0a1b")).toBeTruthy();

    const accessRegion = screen.getByRole("region", { name: "Access State" });
    await within(accessRegion).findByText("xray-main");
    expect(within(accessRegion).getByText("Нода ещё не подтвердила последнюю версию")).toBeTruthy();

    const queue = screen.getByRole("region", { name: "Очередь команд" });
    await within(queue).findByText("Выполнена");
    expect(within(queue).getByText("Нужна проверка")).toBeTruthy();
    expect(within(queue).getByText("deadline passed after delivery")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /токен регистрации/ })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Все ноды" }));
    await screen.findByRole("table", { name: "Ноды" });
  });

  it("an Operator adds a node and issues an enrollment token shown once", async () => {
    const created = { ...ru1, id: "44444444-4444-4444-8444-444444444444", name: "nl-1" };
    const panel = fakePanel(nodesPanel("operator", {
      "GET /api/v1/alerts": [alerts([])],
      "GET /api/v1/nodes": [nodes([])],
      "POST /api/v1/nodes": [{ status: 201, body: created }],
      [`GET /api/v1/nodes/${created.id}/commands`]: [{ status: 200, body: { commands: [], next_after: null } }],
      [`GET /api/v1/nodes/${created.id}/access`]: [{ status: 200, body: { instances: [], next_after: null } }],
      [`POST /api/v1/nodes/${created.id}/enrollment-tokens`]: [{ status: 201, body: {
        node_id: created.id, token: "mimas_enroll_secret", expires_at: "2026-12-04T11:00:00Z", ca_fingerprint: "sha256:ab12cd",
      } }],
    }));
    render(<App />);
    await signIn();
    fireEvent.click(await screen.findByRole("button", { name: "Добавить ноду" }));
    fireEvent.change(await screen.findByLabelText("Имя новой ноды"), { target: { value: " nl-1 " } });
    fireEvent.click(screen.getByRole("button", { name: "Создать ноду" }));
    await screen.findByRole("heading", { name: "nl-1", level: 1 });
    const create = panel.last("POST", "/api/v1/nodes")!;
    expect(create.body).toEqual({ name: "nl-1" });
    expect(create.headers["X-Mimas-CSRF"]).toBe("csrf-full");
    expect(screen.getByText("Ждёт регистрации")).toBeTruthy();
    await screen.findByText("Команд пока не было.");
    expect(screen.getByText("Доступов на ноде пока нет.")).toBeTruthy();

    fireEvent.change(screen.getByLabelText("Срок токена"), { target: { value: "24h" } });
    fireEvent.click(screen.getByRole("button", { name: "Выпустить токен регистрации" }));
    await screen.findByText("mimas_enroll_secret");
    const issue = panel.last("POST", `/api/v1/nodes/${created.id}/enrollment-tokens`)!;
    expect(issue.body).toEqual({ expires_in: "24h" });
    expect(issue.headers["X-Mimas-CSRF"]).toBe("csrf-full");
    expect(screen.getByText(/показывается один раз/)).toBeTruthy();

    // Leaving the card forgets the token: it is not shown again.
    fireEvent.click(screen.getByRole("button", { name: "Все ноды" }));
    await screen.findByRole("heading", { name: "Ноды", level: 1 });
    await waitFor(() => expect(screen.queryByText("mimas_enroll_secret")).toBeNull());
  });

  it("a node list longer than a page is read further on request", async () => {
    const panel = fakePanel(nodesPanel("read_only", {
      "GET /api/v1/alerts": [alerts([])],
      "GET /api/v1/nodes": [nodes([])],
      "GET /api/v1/nodes?limit=100": [nodes([eu1], "eu-1")],
      "GET /api/v1/nodes?limit=100&after=eu-1": [nodes([eu2])],
    }));
    render(<App />);
    await signIn();
    fireEvent.click(within(await screen.findByRole("navigation", { name: "Разделы" })).getByRole("button", { name: "Ноды" }));
    const table = await screen.findByRole("table", { name: "Ноды" });
    await within(table).findByText("eu-1");
    fireEvent.click(screen.getByRole("button", { name: "Показать ещё" }));
    await within(table).findByText("eu-2");
    expect(panel.last("GET", "/api/v1/nodes?limit=100&after=eu-1")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Показать ещё" })).toBeNull();
  });
});
