// The administrative API as the UI uses it (ADR-0023). A browser session
// lives in the HttpOnly cookie; its CSRF token is kept only in this page's
// memory (ADR-0023 п. 15) and sent on every changing request. The browser
// adds Origin itself.

export type Localized = { ru: string; en: string };

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly text: Localized | null;
  readonly next: Localized | null;
  readonly retryAfter: number | null;

  constructor(status: number, code: string, text: Localized | null, next: Localized | null, retryAfter: number | null) {
    super(code);
    this.status = status;
    this.code = code;
    this.text = text;
    this.next = next;
    this.retryAfter = retryAfter;
  }
}

/** NetworkError: no answer from the panel at all (a closed tunnel). */
export class NetworkError extends Error {}

let csrf: string | null = null;

export function setCsrf(token: string | null): void {
  csrf = token;
}

export function hasCsrf(): boolean {
  return csrf !== null;
}

function localized(v: unknown): Localized | null {
  if (v && typeof v === "object" && typeof (v as Localized).ru === "string" && typeof (v as Localized).en === "string") {
    return v as Localized;
  }
  return null;
}

/** request sends one request; an answer that is not 2xx becomes an ApiError. */
async function request(method: string, path: string, body?: unknown, accept = "application/json"): Promise<Response> {
  const headers: Record<string, string> = { Accept: accept };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
  }
  if (method !== "GET" && method !== "HEAD" && csrf !== null) {
    headers["X-Mimas-CSRF"] = csrf;
  }
  let res: Response;
  try {
    res = await fetch(path, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      credentials: "same-origin",
      cache: "no-store",
    });
  } catch {
    throw new NetworkError("no answer");
  }
  if (!res.ok) {
    let data: Record<string, unknown> = {};
    try {
      data = (await res.json()) as Record<string, unknown>;
    } catch {
      // No catalog body: the code below says "unexpected".
    }
    const wait = Number(res.headers.get("Retry-After"));
    throw new ApiError(
      res.status,
      typeof data.error === "string" ? data.error : "unexpected",
      localized(data.text),
      localized(data.next),
      Number.isFinite(wait) && wait > 0 ? wait : null,
    );
  }
  return res;
}

export async function call<T>(method: string, path: string, body?: unknown): Promise<T> {
  const res = await request(method, path, body);
  if (res.status === 204) {
    return undefined as T;
  }
  try {
    return (await res.json()) as T;
  } catch {
    throw new ApiError(res.status, "unexpected", null, null, null);
  }
}

/** A page of the audit export: NDJSON text and the cursors in its headers (ADR-0025 §13). */
export type ExportPage = { text: string; through: string | null; nextAfter: string | null };

async function exportPage(query: URLSearchParams): Promise<ExportPage> {
  const res = await request("POST", `/api/v1/audit/export?${query.toString()}`, undefined, "application/x-ndjson");
  return {
    text: await res.text(),
    through: res.headers.get("X-Mimas-Audit-Through"),
    nextAfter: res.headers.get("X-Mimas-Next-After"),
  };
}

export type Stage = "enrollment" | "second_factor" | "recovery" | "full";
export type Role = "administrator" | "operator" | "read_only";

export type SessionReply = { csrf_token: string; role: Role; stage: Stage; expires_at: string };
export type WhoAmI = { admin_id: string; username: string; role: Role; stage: Stage };
export type TotpStatus = { enabled: boolean; recovery_codes_left: number };
export type Admin = { id: string; username: string; role: Role; created_at: string; disabled_at: string | null };
export type AdminChange = { role: Role } | { disabled: boolean };
export type Scope = "users:read" | "entitlements:read" | "entitlements:write";
export type ApiToken = {
  id: string;
  name: string;
  scopes: string[];
  integration: string | null;
  created_at: string;
  expires_at: string;
  revoked_at: string | null;
  last_used_at: string | null;
};
export type TokenPage = { api_tokens: ApiToken[]; next_after: string | null };
export type NewToken = { name: string; scopes: Scope[]; expires_in: string; integration?: string };
export type IssuedToken = { id: string; token: string; name: string; scopes: string[]; integration: string; expires_at: string };
export type Enrollment = { secret: string; otpauth_uri: string; expires_at: string };
export type Confirmed = { recovery_codes: string[]; stage: Stage; csrf_token?: string };

export type Certificate = { serial: string; issued_at: string; not_after: string };
export type Node = {
  id: string;
  name: string;
  created_at: string;
  online: boolean;
  last_seen_at: string | null;
  agent_version: string;
  protocol_version: number;
  certificate: Certificate | null;
};
export type NodePage = { nodes: Node[]; ca_fingerprint: string; next_after: string | null };
export type EnrollmentToken = { node_id: string; token: string; expires_at: string; ca_fingerprint: string };
export type CommandState = "queued" | "delivered" | "applied" | "failed" | "needs_check" | "expired";
export type Command = {
  id: string;
  seq: number;
  kind: string;
  state: CommandState;
  created_at: string;
  deadline: string;
  delivered_at: string | null;
  delivery_count: number;
  finished_at: string | null;
  reason: string;
  blocked_reason: string;
};
export type CommandPage = { commands: Command[]; next_after: string | null };
export type AccessInstance = {
  engine_instance: string;
  seq: number;
  applied_seq: number;
  applied_at: string | null;
  in_sync: boolean;
};
export type AccessPage = { instances: AccessInstance[]; next_after: string | null };
export type Severity = "info" | "warning" | "critical";
export type Alert = {
  id: string;
  code: string;
  severity: Severity;
  state: string;
  first_seen_at: string;
  last_seen_at: string;
  occurrences: number;
  text: Localized;
  next: Localized;
};
export type AlertPage = { alerts: Alert[]; next_after: string | null };
export type RecoveryMark = {
  restore_id: string;
  backup_sha256: string;
  backup_created_at: string;
  phase: 1 | 2;
  started_at: string;
};
export type AccessEvidence = { instance: string; version: number; hash?: string };
export type ReportedEvidence = {
  control_epoch: number;
  command_seq: number;
  usage_counter_epoch: number;
  usage_seq: number;
  access_states: AccessEvidence[];
  reported_at: string;
};
export type Unreachable = {
  reason: string;
  declared_by: string;
  declared_at: string;
  leases_until: string | null;
  uncertain_rights: number;
};
export type Declaration = Unreachable & { declared: boolean; already: boolean; node_id: string; restore_id: string };
/** Older panels omit unreachable. Only an explicit null means the action is available. */
export type NodeEvidence = { node_id: string; name: string; evidence: ReportedEvidence | null; unreachable?: Unreachable | null; reconciled?: boolean };
export type RecoveryChecks = {
  epoch_ready: boolean;
  pending_nodes: number;
  pending_rights: number;
  pending_integrations: number;
};
/** What the nodes reported after the restore (A2 step 9в); at most 1024 nodes are listed, the counts cover all. */
export type EvidenceReport = {
  restore_id: string;
  checks?: RecoveryChecks;
  panel_epoch: number;
  max_epoch: number;
  nodes_total: number;
  nodes_reported: number;
  nodes: NodeEvidence[];
};
/** evidence is absent from a panel before step 9в. */
export type RecoveryMode = { recovery_mode: RecoveryMark | null; evidence?: EvidenceReport | null };
/** PendingRight: a right not yet reconciled in this restore (ADR-0024 п. 7а). */
export type PendingRight = {
  id: string;
  integration: string;
  external_id: string;
  user_handle: string;
  version: number;
  state: "active" | "suspended";
};
export type PendingPage = { rights: PendingRight[]; unreconciled: number; next_after: string | null };

export type User = { id: string; handle: string; display_name: string | null };
export type UserPage = { users: User[]; next_after: string | null };
export type Effective = "active" | "expired" | "suspended" | "revoked";
export type Entitlement = {
  external_id: string;
  user_handle: string;
  version: number;
  state: string;
  effective: Effective;
  valid_until: string | null;
  quota_bytes: number | null;
  updated_at: string;
};
export type EntitlementPage = { entitlements: Entitlement[]; next_after: string | null };
export type UsageState = "no_reports" | "confirmed" | "stale" | "uncertain";
export type Usage = {
  up: number;
  down: number;
  uncertain: boolean;
  state: UsageState;
  last_report_at: string | null;
  stale_nodes: string[];
};
export type AuditEvent = {
  id: number;
  occurred_at: string;
  actor: { kind: string; id?: string };
  action: string;
  target_kind?: string;
  target_id?: string;
  outcome?: string;
  details: unknown;
};
export type AuditPage = { events: AuditEvent[]; next_after: string | null };
export type AuditFilter = { action: string; target_id: string };

/** pagePath adds the page size and the cursor of the next page (ADR-0017 pages). */
export function pagePath(path: string, limit: number, after: string | null, extra: Record<string, string> = {}): string {
  const q = new URLSearchParams({ limit: String(limit) });
  if (after) {
    q.set("after", after);
  }
  for (const [name, value] of Object.entries(extra)) {
    if (value) {
      q.set(name, value);
    }
  }
  return `${path}?${q.toString()}`;
}

const integrationPath = (integration: string) => `/api/v1/admin/integrations/${encodeURIComponent(integration)}/entitlements`;

/** A new browser session: remember its CSRF token. */
function remember<T extends { csrf_token?: string }>(reply: T): T {
  if (reply.csrf_token) {
    setCsrf(reply.csrf_token);
  }
  return reply;
}

export const api = {
  whoami: () => call<WhoAmI>("GET", "/api/v1/whoami"),
  setup: (setup_token: string, username: string, password: string) =>
    call<{ id: string; username: string }>("POST", "/api/v1/setup", { setup_token, username, password }),
  login: async (username: string, password: string) =>
    remember(await call<SessionReply>("POST", "/api/v1/sessions", { username, password, web: true })),
  secondFactor: async (answer: { code: string } | { recovery_code: string }) =>
    remember(await call<SessionReply>("POST", "/api/v1/sessions/current/second-factor", answer)),
  startEnrollment: () => call<Enrollment>("POST", "/api/v1/me/totp/enrollment"),
  confirmEnrollment: async (code: string) =>
    remember(await call<Confirmed>("POST", "/api/v1/me/totp/enrollment/confirm", { code })),
  nodes: (limit: number, after: string | null) => call<NodePage>("GET", pagePath("/api/v1/nodes", limit, after)),
  createNode: (name: string) => call<Node>("POST", "/api/v1/nodes", { name }),
  enrollmentToken: (id: string, expiresIn: string) =>
    call<EnrollmentToken>("POST", `/api/v1/nodes/${encodeURIComponent(id)}/enrollment-tokens`, { expires_in: expiresIn }),
  commands: (id: string) => call<CommandPage>("GET", `/api/v1/nodes/${encodeURIComponent(id)}/commands`),
  access: (id: string) => call<AccessPage>("GET", `/api/v1/nodes/${encodeURIComponent(id)}/access`),
  alerts: () => call<AlertPage>("GET", "/api/v1/alerts"),
  recoveryMode: () => call<RecoveryMode>("GET", "/api/v1/recovery-mode"),
  finishRecovery: (restoreId: string) =>
    call<{ finished: boolean; restore_id: string }>("POST", "/api/v1/recovery-mode/finish", { restore_id: restoreId }),
  declareUnreachable: (id: string, reason: string) =>
    call<Declaration>("POST", `/api/v1/nodes/${encodeURIComponent(id)}/declare-unreachable`, { reason }),
  advanceEpoch: (signed: string) =>
    call<{ recovery_mode: RecoveryMark; control_epoch: number }>("POST", "/api/v1/recovery-mode/epoch-advance", { epoch_advance: signed }),
  pendingRights: (limit: number, after: string | null) =>
    call<PendingPage>("GET", pagePath("/api/v1/recovery-mode/rights", limit, after)),
  confirmRight: (id: string, version: number, reason: string) =>
    call<{ confirmed: boolean; already: boolean }>("POST", `/api/v1/recovery-mode/rights/${encodeURIComponent(id)}/confirm`,
      { version, reason }),
  acknowledgeAlert: (id: string, occurrences: number) =>
    call<void>("POST", `/api/v1/alerts/${encodeURIComponent(id)}/acknowledge`, { occurrences }),
  users: (limit: number, after: string | null) => call<UserPage>("GET", pagePath("/api/v1/users", limit, after)),
  entitlements: (integration: string, limit: number, after: string | null) =>
    call<EntitlementPage>("GET", pagePath(integrationPath(integration), limit, after)),
  usage: (integration: string, externalId: string) =>
    call<{ external_id: string; usage: Usage }>("GET", `${integrationPath(integration)}/${encodeURIComponent(externalId)}/usage`),
  audit: (filter: AuditFilter, limit: number, after: string | null) =>
    call<AuditPage>("GET", pagePath("/api/v1/audit", limit, after, filter)),
  /** confirm: a fresh TOTP confirmation of this session for dangerous operations (ADR-0023 п. 16). */
  confirm: (code: string) => call<{ confirmed_until: string }>("POST", "/api/v1/sessions/current/confirmation", { code }),
  exportPage,
  changePassword: (current_password: string, new_password: string) =>
    call<void>("PUT", "/api/v1/me/password", { current_password, new_password }),
  totp: () => call<TotpStatus>("GET", "/api/v1/me/totp"),
  newRecoveryCodes: () => call<{ recovery_codes: string[] }>("POST", "/api/v1/me/recovery-codes"),
  admins: () => call<{ admins: Admin[] }>("GET", "/api/v1/admins"),
  createAdmin: (username: string, password: string, role: Role) =>
    call<{ id: string; username: string; role: Role }>("POST", "/api/v1/admins", { username, password, role }),
  updateAdmin: (id: string, change: AdminChange) => call<void>("PATCH", `/api/v1/admins/${encodeURIComponent(id)}`, change),
  tokens: (limit: number, after: string | null) => call<TokenPage>("GET", pagePath("/api/v1/api-tokens", limit, after)),
  createToken: (token: NewToken) => call<IssuedToken>("POST", "/api/v1/api-tokens", token),
  revokeToken: (id: string) => call<void>("DELETE", `/api/v1/api-tokens/${encodeURIComponent(id)}`),
  logout: async () => {
    try {
      await call<void>("DELETE", "/api/v1/sessions/current");
    } finally {
      setCsrf(null);
    }
  },
};
