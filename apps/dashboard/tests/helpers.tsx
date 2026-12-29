import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "@testing-library/react";
import { createMemoryRouter, RouterProvider } from "react-router";
import { vi } from "vitest";
import { ToastProvider } from "../src/components/toast";
import { routes } from "../src/routes";

type Reply = { status?: number; body?: unknown; response?: Response };
export type Call = { method: string; path: string; headers: Headers; body: unknown };

export const me = {
  user: { id: "user_1", email: "a@example.com", name: "Ada", email_verified_at: "2026-01-01T00:00:00Z" },
  session: { method: "password", limited_to_organization_id: null, mfa: false, step_up_until: null },
  organizations: [{ id: "org_1", name: "Acme", slug: "acme", role: "owner", access: "ok", permissions: ["org:read", "projects:read", "projects:write", "scenarios:write", "scenarios:approve", "runs:execute", "findings:write", "repairs:propose", "repairs:approve", "reports:read"] }],
};
/** The signed-in person with exactly these permissions, and other changes to the session or the organization. */
export const meWith = (permissions: string[], org: object = {}, session: object = {}) => ({ ...me, session: { ...me.session, ...session }, organizations: [{ ...me.organizations[0], permissions, ...org }] });
export const page = (...items: unknown[]) => ({ items, next_cursor: null });
export const project = { id: "p1", workspace_id: "ws", name: "Shop", description: "", state: "ready", autonomy: "test", budgets: {}, quality_gate: {}, exclude_patterns: [], archived_at: null, created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z" };

/** Serves "METHOD /path" (without /api/v1 and the query) from a table. Anything else is an empty page. */
export function open(at: string, table: Record<string, Reply | ((c: Call) => Reply)> = {}) {
  const calls: Call[] = [];
  const all: typeof table = { "GET /auth/me": { body: me }, "GET /projects/p1": { body: project }, ...table };
  const nothingLive = { body: { jobs: [], job_id: null, number: 0, frame: null, held: null } };
  vi.stubGlobal("fetch", vi.fn(async (input: string, init: RequestInit = {}) => {
    const path = input.replace("/api/v1", "");
    const call = { method: init.method ?? "GET", path, headers: new Headers(init.headers), body: typeof init.body === "string" ? JSON.parse(init.body) : undefined };
    calls.push(call);
    const found = all[`${call.method} ${path.split("?")[0]}`] ?? (/^\/test-runs\/[^/]+\/live$/.test(path.split("?")[0]!) ? nothingLive : { body: page() });
    const r = typeof found === "function" ? found(call) : found;
    return r.response ?? new Response(r.status === 204 ? null : JSON.stringify(r.body ?? {}), { status: r.status ?? 200, headers: { "Content-Type": "application/json" } });
  }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const router = createMemoryRouter(routes, { initialEntries: [at] });
  render(<QueryClientProvider client={client}><ToastProvider><RouterProvider router={router} /></ToastProvider></QueryClientProvider>);
  return { calls, router };
}
