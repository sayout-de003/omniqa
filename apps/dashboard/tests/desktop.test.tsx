import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { DesktopBridge, DesktopState } from "../src/lib/desktop";
import { keyInput, place, queued } from "../src/lib/live-input";
import { address, isPrivate } from "../src/pages/test-app";
import { type Call, meWith, open, page } from "./helpers";

const at = "2026-01-01T00:00:00Z";
const all = ["org:read", "projects:read", "projects:write", "environments:manage", "integrations:manage", "credentials:manage", "apikeys:manage", "runs:execute", "scenarios:write", "reports:read"];
const as = { "GET /auth/me": { body: meWith(all) }, "GET /workspaces": { body: page({ id: "ws", name: "Main" }) } };
const env = { id: "e1", project_id: "p2", name: "Website", base_url: "https://shop.example.com", allowed_apps: [], created_at: at };
const run = { id: "r1", project_id: "p1", environment_id: "e1", kind: "full", trigger: "manual", status: "running", status_detail: "", commit_sha: null, branch: null, pull_request: null, application_version: null, trace_id: "", summary: {}, gate: {}, needs_approval: false, config: {}, pause_requested: false, cancel_requested: false, started_at: at, finished_at: null, created_at: at };
const added = { ...as, "POST /projects": { status: 201, body: { id: "p2", name: "Shop" } }, "POST /projects/p2/environments": { status: 201, body: env }, "POST /projects/p2/test-runs": { status: 201, body: { ...run, project_id: "p2" } }, "GET /test-runs/r1": { body: { ...run, project_id: "p2" } } };
const sent = (calls: Call[], method: string, path: string) => calls.filter((c) => c.method === method && c.path === path);

const start: DesktopState = { version: "0.1.0", platform: "darwin", computer: "Ada’s Mac", server: "http://localhost", agentId: "a1", agent: { state: "running", detail: "" }, browser: { state: "ready", percent: 100, detail: "" }, folders: [], desktop: false, mobile: false, android: true, ios: false, claude: { connected: false, keyId: null } };
const agent = (operations: string[]) => page({ id: "a1", name: "Ada’s Mac", online: true, version: "1", operations, local_paths: [], last_seen_at: at, revoked_at: null, created_at: at });
function app(changes: Partial<DesktopState> = {}, more: Partial<DesktopBridge> = {}) {
  let state = { ...start, ...changes };
  const set = async (v: Partial<DesktopState>) => (state = { ...state, ...v });
  const door = {
    state: vi.fn(async () => state), onChange: vi.fn(() => () => undefined), pair: vi.fn((g: { id: string }) => set({ agentId: g.id })), unpair: vi.fn(() => set({ agentId: null })), retry: vi.fn(() => set({})),
    log: vi.fn(async () => ""), chooseFolder: vi.fn(async () => null), removeFolder: vi.fn(() => set({})), chooseApp: vi.fn(async () => ({ path: "/Applications/Notes.app", name: "Notes", kind: "desktop" as const })),
    droppedApp: vi.fn(), allow: vi.fn((what: "desktop" | "mobile", on: boolean) => set({ [what]: on })), findClaude: vi.fn(async () => true), connectClaude: vi.fn((g: { keyId: string }) => set({ claude: { connected: true, keyId: g.keyId } })),
    disconnectClaude: vi.fn(() => set({ claude: { connected: false, keyId: null } })), askClaude: vi.fn(async () => true), ...more,
  };
  window.omniqaDesktop = door as DesktopBridge;
  return door;
}
afterEach(() => { delete window.omniqaDesktop; });

describe("addresses", () => {
  it("get the scheme that people leave out", () => {
    expect(address("shop.example.com/cart")).toBe("https://shop.example.com/cart");
    expect(address("localhost:3000")).toBe("http://localhost:3000");
    expect(address("192.168.1.4:8080/x")).toBe("http://192.168.1.4:8080/x");
    expect(address("https://a.example")).toBe("https://a.example");
    expect(address("javascript:alert(1)")).toBe("javascript:alert(1)"); // the server refuses it
  });
  it("of one's own network are known", () => {
    expect(isPrivate("http://localhost:3000/")).toBe(true);
    expect(isPrivate("http://172.20.0.1/")).toBe(true);
    expect(isPrivate("https://172.example.com/")).toBe(false);
  });
});

describe("testing an app", () => {
  it("starts a run on a site that needs no proof", async () => {
    const { calls, router } = open("/test", { ...added, "GET /environments/e1/ownership": { body: { needed: false, proven: true, host: "" } } });
    await userEvent.type(await screen.findByLabelText("Name"), "Shop");
    await userEvent.type(screen.getByLabelText("Address"), "shop.example.com");
    await userEvent.click(screen.getByRole("button", { name: "Start" }));
    await waitFor(() => expect(router.state.location.pathname).toBe("/projects/p2/runs/r1"));
    expect(sent(calls, "POST", "/projects/p2/environments")[0]!.body).toMatchObject({ base_url: "https://shop.example.com", agent_id: null, is_production: false });
    expect(sent(calls, "POST", "/projects/p2/test-runs")[0]!.headers.get("Idempotency-Key")).toBeTruthy();
  });
  it("asks for proof first, and can start with looking only", async () => {
    const { calls } = open("/test", { ...added, "GET /environments/e1/ownership": { body: { needed: true, proven: false, host: "shop.example.com" } } });
    await userEvent.type(await screen.findByLabelText("Name"), "Shop");
    await userEvent.type(screen.getByLabelText("Address"), "shop.example.com");
    await userEvent.click(screen.getByRole("button", { name: "Start" }));
    expect(await screen.findByRole("heading", { name: "Is this site yours?" })).toBeVisible();
    expect(sent(calls, "POST", "/projects/p2/test-runs")).toHaveLength(0);
    await userEvent.click(screen.getByRole("button", { name: "Start the tests" }));
    await waitFor(() => expect(sent(calls, "POST", "/projects/p2/test-runs")).toHaveLength(1));
  });
  it("does not make a second project when a later step failed", async () => {
    let tries = 0;
    const { calls } = open("/test", { ...added, "GET /environments/e1/ownership": { body: { needed: false, proven: true, host: "" } }, "POST /projects/p2/environments": () => (tries++ ? { status: 201, body: env } : { status: 422, body: { error: { code: "invalid", message: "This host does not exist." } } }) });
    await userEvent.type(await screen.findByLabelText("Name"), "Shop");
    await userEvent.type(screen.getByLabelText("Address"), "shop.example.com");
    await userEvent.click(screen.getByRole("button", { name: "Start" }));
    expect(await screen.findByText("This host does not exist.")).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Start" }));
    await waitFor(() => expect(sent(calls, "POST", "/projects/p2/test-runs")).toHaveLength(1));
    expect(sent(calls, "POST", "/projects")).toHaveLength(1);
  });
  it("refuses localhost without the app", async () => {
    const { calls } = open("/test", added);
    await userEvent.type(await screen.findByLabelText("Name"), "Shop");
    await userEvent.type(screen.getByLabelText("Address"), "localhost:3000");
    await userEvent.click(screen.getByRole("button", { name: "Start" }));
    expect(await screen.findByText(/only exists on your own computer/)).toBeVisible();
    expect(sent(calls, "POST", "/projects")).toHaveLength(0);
  });
  it("tests a program of this computer, after the person allowed it", async () => {
    const door = app();
    const { calls } = open("/test", { ...added, "GET /integrations/local-agents": { body: agent(["desktop.discover"]) } });
    await userEvent.click(await screen.findByRole("button", { name: "Choose a program" }));
    expect(await screen.findByLabelText("Name")).toHaveValue("Notes");
    await userEvent.click(screen.getByRole("button", { name: "Start" }));
    await waitFor(() => expect(sent(calls, "POST", "/projects/p2/test-runs")).toHaveLength(1));
    expect(door.allow).toHaveBeenCalledWith("desktop", true);
    expect(sent(calls, "POST", "/projects/p2/environments")[0]!.body).toMatchObject({ agent_id: "a1", allowed_apps: ["/Applications/Notes.app"] });
  });
  it("adds nothing when the person says no", async () => {
    app({}, { allow: vi.fn(async () => start) });
    const { calls } = open("/test", { ...added, "GET /integrations/local-agents": { body: agent([]) } });
    await userEvent.click(await screen.findByRole("button", { name: "Choose a program" }));
    await userEvent.click(screen.getByRole("button", { name: "Start" }));
    expect(await screen.findByText(/may not control apps/)).toBeVisible();
    expect(sent(calls, "POST", "/projects")).toHaveLength(0);
  });
});

describe("this computer", () => {
  it("offers only downloads with a plain file name", async () => {
    open("/computer", as);
    const known = globalThis.fetch;
    vi.stubGlobal("fetch", vi.fn(async (input: string, init?: RequestInit) => input === "/downloads/latest.json"
      ? new Response(JSON.stringify({ version: "0.1.0", files: [{ name: "OmniQA-mac-arm64.dmg", label: "Mac" }, { name: "../x.exe", label: "Bad" }] }), { headers: { "Content-Type": "application/json" } }) : known(input, init)));
    expect(await screen.findByRole("link", { name: "Mac" })).toHaveAttribute("href", "/downloads/OmniQA-mac-arm64.dmg");
    expect(screen.queryByRole("link", { name: "Bad" })).toBeNull();
  });
  it("gives Claude a key with few rights, and takes it back when the person says no", async () => {
    app({}, { connectClaude: vi.fn(async () => null) });
    const { calls } = open("/computer", { ...as, "POST /api-keys": { status: 201, body: { id: "k1", token: "omni_secret" } }, "DELETE /api-keys/k1": { status: 204 }, "GET /integrations/local-agents": { body: agent([]) } });
    await userEvent.click(await screen.findByRole("button", { name: "Connect Claude Code" }));
    await waitFor(() => expect(sent(calls, "DELETE", "/api-keys/k1")).toHaveLength(1));
    expect(sent(calls, "POST", "/api-keys")[0]!.body).toMatchObject({ scopes: ["projects:read", "projects:write", "environments:manage", "scenarios:write", "runs:execute", "reports:read"] });
  });
  it("is registered once and handed to the app", async () => {
    const door = app({ agentId: null });
    open("/computer", { ...as, "POST /integrations/local-agent/register": { status: 201, body: { id: "a1", token: "t" } } });
    await userEvent.click(await screen.findByRole("button", { name: "Connect this computer" }));
    await waitFor(() => expect(door.pair).toHaveBeenCalledWith({ id: "a1", name: "Ada’s Mac", token: "t" }));
  });
});

describe("the live view", () => {
  const live = { jobs: [{ job_id: "j1", operation: "browser.discover", control: true }], job_id: "j1", number: 3, held: null as string | null, frame: { mime_type: "image/jpeg", data: "AAAA", width: 1280, height: 720, url: "https://shop.example.com/", control: true } };
  it("shows the picture, and sends clicks and keys only after taking over", async () => {
    let held: string | null = null;
    const { calls } = open("/projects/p1/runs/r1", {
      ...as, "GET /test-runs/r1": { body: run }, "GET /test-runs/r1/live": () => ({ body: { ...live, held } }),
      "POST /test-runs/r1/live/take": () => { held = "you"; return { status: 204 }; }, "POST /test-runs/r1/live/input": { status: 204 }, "POST /test-runs/r1/live/release": () => { held = null; return { status: 204 }; },
    });
    expect(await screen.findByAltText("What the test is doing now")).toHaveAttribute("src", "data:image/jpeg;base64,AAAA");
    expect(screen.queryByRole("application")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Take over" }));
    const stage = await screen.findByRole("application");
    stage.getBoundingClientRect = () => ({ left: 0, top: 0, width: 200, height: 100 }) as DOMRect;
    fireEvent.click(stage, { clientX: 100, clientY: 25 });
    fireEvent.keyDown(stage, { key: "Enter" });
    const inputs = () => sent(calls, "POST", "/test-runs/r1/live/input").flatMap((c) => (c.body as { inputs: object[] }).inputs);
    await waitFor(() => expect(inputs()).toEqual([{ kind: "click", x: 0.5, y: 0.25, button: "left", count: 1 }, { kind: "key", text: "Enter" }]));
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Give it back" })));
    await waitFor(() => expect(screen.queryByRole("application")).toBeNull());
  });
  it("turns keys into what the test browser understands", () => {
    const key = (k: string, more = {}) => keyInput({ key: k, ctrlKey: false, metaKey: false, altKey: false, shiftKey: false, ...more });
    expect(key("é")).toEqual({ kind: "text", text: "é" });
    expect(key("A", { shiftKey: true })).toEqual({ kind: "text", text: "A" });
    expect(key("a", { metaKey: true })).toEqual({ kind: "key", text: "ControlOrMeta+a" });
    expect(key("Tab", { shiftKey: true })).toEqual({ kind: "key", text: "Shift+Tab" });
    expect(key("v", { ctrlKey: true })).toBeNull();
    expect(key("Shift", { shiftKey: true })).toBeNull();
  });
  it("puts together what waits", () => {
    expect(queued([{ kind: "text", text: "a" }], { kind: "text", text: "b" })).toEqual([{ kind: "text", text: "ab" }]);
    expect(queued([{ kind: "wheel", dy: 4000 }], { kind: "wheel", dy: 4000 })).toEqual([{ kind: "wheel", dx: 0, dy: 5000 }]);
    expect(queued([{ kind: "click" }], { kind: "click" })).toHaveLength(2);
    expect(place({ clientX: 500, clientY: -1 }, { left: 0, top: 0, width: 100, height: 100 })).toEqual({ x: 1, y: 0 });
  });
});
