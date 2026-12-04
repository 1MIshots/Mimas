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

export async function call<T>(method: string, path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json" };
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
  if (res.status === 204) {
    return undefined as T;
  }
  let data: Record<string, unknown> = {};
  try {
    data = (await res.json()) as Record<string, unknown>;
  } catch {
    if (res.ok) {
      throw new ApiError(res.status, "unexpected", null, null, null);
    }
  }
  if (!res.ok) {
    const wait = Number(res.headers.get("Retry-After"));
    throw new ApiError(
      res.status,
      typeof data.error === "string" ? data.error : "unexpected",
      localized(data.text),
      localized(data.next),
      Number.isFinite(wait) && wait > 0 ? wait : null,
    );
  }
  return data as T;
}

export type Stage = "enrollment" | "second_factor" | "recovery" | "full";
export type Role = "administrator" | "operator" | "read_only";

export type SessionReply = { csrf_token: string; role: Role; stage: Stage; expires_at: string };
export type WhoAmI = { username: string; role: Role; stage: Stage };
export type Enrollment = { secret: string; otpauth_uri: string; expires_at: string };
export type Confirmed = { recovery_codes: string[]; stage: Stage; csrf_token?: string };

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
  logout: async () => {
    try {
      await call<void>("DELETE", "/api/v1/sessions/current");
    } finally {
      setCsrf(null);
    }
  },
};
