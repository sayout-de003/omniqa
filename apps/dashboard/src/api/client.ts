/** HTTP client. Session cookie + CSRF header + the current organization. */

export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
    readonly requestId = "",
    readonly details: unknown = null,
  ) {
    super(message);
  }

  /** Messages by field name, from a 422 answer. */
  get fields(): Record<string, string> {
    if (!Array.isArray(this.details)) return {};
    const out: Record<string, string> = {};
    for (const d of this.details as { loc?: unknown[]; message?: string }[]) {
      const name = d.loc?.at(-1);
      if (typeof name === "string" && d.message) out[name] = d.message;
    }
    return out;
  }
}

const ORG_KEY = "omniqa.org";
let orgId: string | null = localStorage.getItem(ORG_KEY);
export const currentOrg = () => orgId;
export function setCurrentOrg(id: string | null) {
  orgId = id;
  if (id) localStorage.setItem(ORG_KEY, id);
  else localStorage.removeItem(ORG_KEY);
}

export type Params = Record<string, string | number | boolean | null | undefined>;

export function url(path: string, params?: Params) {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(params ?? {})) if (v !== undefined && v !== null && v !== "") q.set(k, String(v));
  const s = q.toString();
  return `/api/v1${path}${s ? `?${s}` : ""}`;
}

async function toError(r: Response): Promise<ApiError> {
  const body = await r.json().catch(() => null);
  const e = body?.error;
  return new ApiError(
    r.status,
    e?.code ?? "http_error",
    e?.message ?? `The server answered with status ${r.status}.`,
    e?.request_id ?? r.headers.get("x-request-id") ?? "",
    e?.details,
  );
}

/** Set while someone is signed in. `confirm` asks them to prove who they are and answers whether they did.
 *  `refused` hears that this session may not enter, or no longer exists. */
export type Guard = { confirm: () => Promise<boolean>; refused: (e: ApiError) => void };
let guard: Guard | null = null;
let confirming: Promise<boolean> | null = null;
export function setGuard(g: Guard | null) { guard = g; }

const refusals = ["mfa_required", "sso_required", "ip_not_allowed"];
const isRefusal = (e: ApiError) => e.status === 401 || (e.status === 403 && refusals.includes(e.code));

/** A call that needs a fresh proof of identity asks for it once, and is then sent again unchanged. */
export async function send(path: string, init: RequestInit = {}, params?: Params): Promise<Response> {
  try {
    return await once(path, init, params);
  } catch (e) {
    if (!(e instanceof ApiError) || !guard) throw e;
    if (isRefusal(e) && !path.startsWith("/auth/")) guard.refused(e);
    if (e.status !== 403 || e.code !== "step_up_required") throw e;
    // Several calls can wait for the same answer.
    confirming ??= guard.confirm().finally(() => { confirming = null; });
    if (!(await confirming)) throw new ApiError(403, "step_up_cancelled", "Nothing was changed, because you did not confirm that it is you.");
    return once(path, init, params);
  }
}

async function once(path: string, init: RequestInit, params?: Params): Promise<Response> {
  const headers = new Headers(init.headers);
  if (orgId) headers.set("X-Organization-Id", orgId);
  if (init.method && init.method !== "GET") headers.set("X-OmniQA-CSRF", "1");
  let r: Response;
  try {
    r = await fetch(url(path, params), { ...init, headers, credentials: "same-origin" });
  } catch (e) {
    if ((e as Error).name === "AbortError") throw e;
    throw new ApiError(0, "network", "Could not reach OmniQA. Check your connection and try again.");
  }
  if (!r.ok) throw await toError(r);
  return r;
}

export async function request<T>(method: string, path: string, body?: unknown, params?: Params, headers?: HeadersInit): Promise<T> {
  const h = new Headers(headers);
  if (body !== undefined) h.set("Content-Type", "application/json");
  const r = await send(path, { method, headers: h, body: body === undefined ? undefined : JSON.stringify(body) }, params);
  if (r.status === 204) return undefined as T;
  const text = await r.text();
  return (text ? JSON.parse(text) : undefined) as T;
}

export type SseMessage = { id: string; event: string; data: string };

/** Splits a text/event-stream buffer. Returns whole messages and the unfinished rest. */
export function parseSse(buffer: string): { messages: SseMessage[]; rest: string } {
  const blocks = buffer.replace(/\r\n?/g, "\n").split("\n\n");
  const rest = blocks.pop() ?? "";
  const messages: SseMessage[] = [];
  for (const b of blocks) {
    const m: SseMessage = { id: "", event: "message", data: "" };
    const data: string[] = [];
    for (const line of b.split("\n")) {
      if (line.startsWith(":")) continue;
      const i = line.indexOf(":");
      const field = i < 0 ? line : line.slice(0, i);
      const value = i < 0 ? "" : line.slice(i + 1).replace(/^ /, "");
      if (field === "data") data.push(value);
      else if (field === "id") m.id = value;
      else if (field === "event") m.event = value;
    }
    if (data.length) messages.push({ ...m, data: data.join("\n") });
  }
  return { messages, rest };
}

/** Server-sent events over fetch, because EventSource cannot send the organization header.
 *  Reconnects from the last id until aborted. Resolves when the server ends with an `end` event. */
export async function stream(
  path: string,
  on: { message: (m: SseMessage) => void; state: (s: "live" | "reconnecting") => void },
  signal: AbortSignal,
) {
  let last = "";
  let failures = 0;
  while (!signal.aborted) {
    try {
      const r = await send(path, { signal, headers: { Accept: "text/event-stream", ...(last ? { "Last-Event-ID": last } : {}) } });
      const reader = r.body!.pipeThrough(new TextDecoderStream()).getReader();
      on.state("live");
      failures = 0;
      let buffer = "";
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        const parsed = parseSse(buffer + value);
        buffer = parsed.rest;
        for (const m of parsed.messages) {
          if (m.id) last = m.id;
          if (m.event === "end") return;
          on.message(m);
        }
      }
    } catch (e) {
      if (signal.aborted) return;
      if (e instanceof ApiError && e.status >= 400 && e.status < 500 && e.status !== 429) throw e;
      failures++;
    }
    on.state("reconnecting");
    await new Promise((r) => setTimeout(r, Math.min(1000 * 2 ** failures, 15000)));
  }
}
