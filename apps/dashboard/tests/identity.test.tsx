import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { ssoProblem } from "../src/pages/auth";
import { type Call, me, meWith, open } from "./helpers";

const fail = (status: number, code: string, message = code) => ({ status, body: { error: { code, message } } });
const user = { body: me.user };
const noFactor = { enabled: false, totp: false, passkeys: [], passkeys_available: true, recovery_codes_left: 0 };
const withApp = { ...noFactor, enabled: true, totp: true, recovery_codes_left: 8 };
const at = "2026-01-01T00:00:00Z";

async function password() {
  await userEvent.type(screen.getByLabelText("Email"), "a@example.com");
  await userEvent.type(screen.getByLabelText("Password"), "correct horse");
  await userEvent.click(screen.getByRole("button", { name: "Sign in" }));
}

describe("signing in with a second step", () => {
  it("asks for a code after a 202, and sends it with the challenge", async () => {
    const { calls } = open("/sign-in", { "POST /auth/login": { status: 202, body: { mfa_required: true, challenge: "ch_1", methods: ["totp", "recovery_code"] } }, "POST /auth/mfa/verify": user });
    await password();
    expect(await screen.findByRole("heading", { name: "One more step" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "Use a passkey" })).toBeNull();
    await userEvent.type(screen.getByLabelText("Code"), "123456");
    await userEvent.click(screen.getByRole("button", { name: "Sign in" }));
    await waitFor(() => expect(calls.find((c) => c.path === "/auth/mfa/verify")?.body).toEqual({ challenge: "ch_1", code: "123456" }));
  });
  it("keeps the step after a wrong code, and starts again when the challenge has expired", async () => {
    let answer = fail(422, "invalid_code", "That code is not right, or it was already used.");
    open("/sign-in", { "POST /auth/login": { status: 202, body: { mfa_required: true, challenge: "ch_1", methods: ["totp"] } }, "POST /auth/mfa/verify": () => answer });
    await password();
    await userEvent.type(await screen.findByLabelText("Code"), "000000");
    await userEvent.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("That code is not right");
    answer = fail(401, "invalid_token", "This sign-in took too long. Start again.");
    await userEvent.click(screen.getByRole("button", { name: "Sign in" }));
    await userEvent.click(await screen.findByRole("button", { name: "Back to sign in" }));
    expect(screen.getByRole("heading", { name: "Sign in" })).toBeVisible();
  });
  it("signs in with a passkey through the browser", async () => {
    const get = vi.fn(async () => ({ toJSON: () => ({ id: "cred" }) }));
    vi.stubGlobal("PublicKeyCredential", { parseCreationOptionsFromJSON: (o: unknown) => o, parseRequestOptionsFromJSON: (o: unknown) => o });
    Object.defineProperty(navigator, "credentials", { configurable: true, value: { get } });
    const { calls } = open("/sign-in", { "POST /auth/login": { status: 202, body: { mfa_required: true, challenge: "ch_1", methods: ["passkey"] } }, "POST /auth/mfa/verify/passkey-options": { body: { challenge: "abc" } }, "POST /auth/mfa/verify": user });
    await password();
    await userEvent.click(await screen.findByRole("button", { name: "Use a passkey" }));
    await waitFor(() => expect(calls.find((c) => c.path === "/auth/mfa/verify")?.body).toEqual({ challenge: "ch_1", passkey: { id: "cred" } }));
    expect(get).toHaveBeenCalledWith({ publicKey: { challenge: "abc" } });
    expect(screen.queryByLabelText("Code")).toBeNull();
  });
});

describe("company sign-in", () => {
  it("explains a refusal in words, without showing what the address says", () => {
    open("/login?sso_error=not_a_member");
    expect(screen.getByRole("alert")).toHaveTextContent("You are not a member of this organization yet.");
    expect(ssoProblem("<b>x</b>")).not.toContain("<b>");
  });
  it("starts with the work email and does not follow an unsafe address", async () => {
    const { calls } = open("/sign-in?next=/projects", { "POST /auth/sso/start": { body: { redirect_url: "javascript:alert(1)" } } });
    await userEvent.click(screen.getByRole("button", { name: "Use your company sign-in" }));
    await userEvent.type(screen.getByLabelText("Work email"), "a@example.com");
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("not safe to open");
    expect(calls.find((c) => c.path === "/auth/sso/start")?.body).toEqual({ email: "a@example.com", redirect_to: "/projects" });
  });
});

describe("confirming who you are", () => {
  const key = { name: "CI", scopes: ["projects:read"] };
  const table = (mfa: object, proven: { ok: boolean }) => ({
    "GET /auth/me": { body: meWith(["apikeys:manage", "projects:read"]) }, "GET /permissions": { body: { "projects:read": "View projects" } }, "GET /auth/mfa": { body: mfa },
    "POST /auth/step-up": () => { proven.ok = true; return { body: { step_up_until: at } }; },
    "POST /api-keys": () => (proven.ok ? { status: 201, body: { id: "k1", token: "oq_secret" } } : fail(403, "step_up_required", "Confirm that it is you, then try again.")),
  });
  async function create() {
    await userEvent.click(await screen.findByRole("button", { name: "Create key" }));
    const dialog = screen.getByRole("dialog", { name: "Create API key" });
    await userEvent.type(within(dialog).getByLabelText("Name"), key.name);
    await userEvent.click(within(dialog).getByRole("button", { name: "Create key" }));
  }
  const posts = (calls: Call[]) => calls.filter((c) => c.method === "POST" && c.path === "/api-keys");

  it("asks once, repeats the same call and shows the secret only until the dialog is closed", async () => {
    const { calls } = open("/settings/api-keys", table(withApp, { ok: false }));
    await create();
    const ask = await screen.findByRole("dialog", { name: "Confirm that it is you" });
    expect(within(ask).queryByLabelText("Your password")).toBeNull();
    await userEvent.type(await within(ask).findByLabelText("Code"), "123456");
    await userEvent.click(within(ask).getByRole("button", { name: "Confirm" }));
    expect(await screen.findByLabelText("Secret value")).toHaveTextContent("oq_secret");
    expect(posts(calls)).toHaveLength(2);
    expect(posts(calls)[1].body).toEqual(posts(calls)[0].body);
    await userEvent.click(within(screen.getByRole("dialog", { name: "Create API key" })).getByRole("button", { name: "Close" }));
    await userEvent.click(screen.getByRole("button", { name: "Create key" }));
    expect(document.body).not.toHaveTextContent("oq_secret");
  });
  it("asks for the password when there is no second factor", async () => {
    const { calls } = open("/settings/api-keys", table(noFactor, { ok: false }));
    await create();
    await userEvent.type(await screen.findByLabelText("Your password"), "correct horse");
    await userEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(posts(calls)).toHaveLength(2));
    expect(calls.find((c) => c.path === "/auth/step-up")?.body).toEqual({ password: "correct horse" });
  });
  it("does not repeat the call when the person closes the question", async () => {
    const { calls } = open("/settings/api-keys", table(withApp, { ok: false }));
    await create();
    await userEvent.click(within(await screen.findByRole("dialog", { name: "Confirm that it is you" })).getByRole("button", { name: "Close" }));
    expect(await screen.findByText(/Nothing was changed/)).toBeVisible();
    expect(posts(calls)).toHaveLength(1);
  });
  it("sends someone from a company sign-in through it again", async () => {
    const { calls } = open("/settings/api-keys", { ...table(withApp, { ok: false }), "GET /auth/me": { body: meWith(["apikeys:manage", "projects:read"], {}, { method: "sso", limited_to_organization_id: "org_1" }) }, "POST /auth/sso/start": { body: { redirect_url: "ftp://idp" } } });
    await create();
    await userEvent.click(await screen.findByRole("button", { name: "Sign in again" }));
    await waitFor(() => expect(calls.find((c) => c.path === "/auth/sso/start")?.body).toEqual({ organization: "acme", redirect_to: "/settings/api-keys", reauthenticate: true }));
    expect(calls.some((c) => c.path === "/auth/mfa")).toBe(false);
  });
});

describe("rules of the organization", () => {
  it("offers the set-up when a second factor is missing, and keeps the recovery codes on screen after that", async () => {
    let done = false;
    open("/", {
      "GET /auth/me": () => ({ body: meWith(["projects:read"], { access: done ? "ok" : "mfa_required" }) }), "GET /auth/mfa": () => ({ body: done ? withApp : noFactor }),
      "POST /auth/mfa/totp": { body: { secret: "ABCDEFGH", otpauth_uri: "otpauth://totp/OmniQA:a%40example.com?secret=ABCDEFGH&issuer=OmniQA" } },
      "POST /auth/mfa/totp/confirm": () => { done = true; return { body: { recovery_codes: ["aaaa-bbbb-cccc-dddd"] } }; },
    });
    expect(await screen.findByRole("heading", { name: "Set up two-step sign-in" })).toBeVisible();
    await userEvent.click(await screen.findByRole("button", { name: "Set up an app" }));
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(await screen.findByText("ABCD EFGH")).toBeVisible();
    await userEvent.type(screen.getByLabelText("Code from the app"), "123456");
    await userEvent.click(screen.getByRole("button", { name: "Turn on" }));
    expect(await screen.findByRole("heading", { name: "Acme" })).toBeVisible();
    expect(screen.getByLabelText("Secret value")).toHaveTextContent("aaaa-bbbb-cccc-dddd");
  });
  it("shows a page when the organization wants its own sign-in", async () => {
    open("/", { "GET /auth/me": { body: meWith([], { access: "sso_required", role: "viewer" }) } });
    expect(await screen.findByRole("button", { name: "Continue to company sign-in" })).toBeVisible();
    expect(screen.queryByText("You are an owner")).toBeNull();
  });
  it("shows a page when a call says that the network is not allowed", async () => {
    let blocked = true;
    open("/projects", { "GET /projects": () => (blocked ? fail(403, "ip_not_allowed", "Your organization does not allow access from this network.") : { body: { items: [], next_cursor: null } }) });
    expect(await screen.findByRole("heading", { name: "This network is not allowed" })).toBeVisible();
    blocked = false;
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByText("No projects yet")).toBeVisible();
  });
  it("goes back to sign-in when the organization ended the session", async () => {
    const { router } = open("/projects", { "GET /projects": fail(401, "session_expired") });
    await waitFor(() => expect(router.state.location.pathname).toBe("/sign-in"));
    expect(router.state.location.search).toBe("?next=%2Fprojects");
  });
  it("does not offer account settings to a company session", async () => {
    const { calls } = open("/settings/account", { "GET /auth/me": { body: meWith([], {}, { method: "sso", limited_to_organization_id: "org_1" }) } });
    expect(await screen.findByText(/through your organization/)).toBeVisible();
    expect(calls.some((c) => c.path === "/auth/mfa" || c.path === "/auth/sessions")).toBe(false);
  });
});
