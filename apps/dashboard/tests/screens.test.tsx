import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { leave } from "../src/lib/leave";
import { me, meWith, open, page } from "./helpers";

const at = "2026-01-01T00:00:00Z";
const missing = { status: 404, body: { error: { code: "not_found", message: "Not found" } } };
const env = { id: "e1", project_id: "p1", name: "Staging", base_url: "https://staging.example.com", application_id: null, allowed_hosts: ["staging.example.com"], allowed_apps: [], is_production: false, allow_destructive: false, allow_security_active: false, agent_id: null, openapi_url: null, state: "ready", state_detail: "", created_at: at };
const load = { profile: "smoke", requests: [{ method: "GET", path: "/", weight: 1 }], role: null, users: 5, seconds: 30, thresholds: { p95_ms: null, error_rate: null, min_rps: null } };
const checks = { share_dependencies: false, load, checks: [
  { key: "load", name: "Load test", description: "Sends many requests.", enabled: false, ready: false, reason: "Load tests are not approved for this environment." },
  { key: "rules", name: "Code rules", description: "Looks for risky code.", enabled: false, ready: true, reason: "" },
] };
const approval = { environment_id: "e1", base_url: env.base_url, max_users: 10, max_requests_per_second: 20, max_seconds: 60, valid: true, approved_by: "user_1", updated_at: at };
const base = { "GET /projects/p1/environments": { body: page(env) }, "GET /projects/p1/checks": { body: checks }, "GET /environments/e1/database": missing, "GET /environments/e1/load-approval": missing };
const all = [...me.organizations[0].permissions, "runs:approve_sensitive", "credentials:manage", "security:manage", "integrations:manage", "environments:manage", "org:manage", "members:read", "billing:read", "billing:manage"];
/** jsdom does not see the file that user-event chose as a filled required field, so a click would not submit. */
const submit = (name: string) => fireEvent.submit(screen.getByRole("button", { name }).closest("form")!);
const as = (permissions: string[]) => ({ "GET /auth/me": { body: meWith(permissions) } });

describe("load tests", () => {
  it("cannot be approved without the confirmation, and send it when it is given", async () => {
    const { calls } = open("/projects/p1/checks", { ...base, ...as(all), "PUT /environments/e1/load-approval": { body: approval } });
    const panel = (await screen.findByRole("heading", { name: "Approval for load tests" })).closest("section")!;
    await userEvent.click(await within(panel).findByRole("button", { name: "Approve" }));
    const submit = await screen.findByRole("button", { name: "Approve load tests" });
    expect(submit).toBeDisabled();
    await userEvent.click(screen.getByRole("checkbox", { name: /its owner and its host agree/ }));
    await userEvent.click(submit);
    await waitFor(() => expect(calls.find((c) => c.method === "PUT")?.body).toEqual({ max_users: 10, max_requests_per_second: 20, max_seconds: 60, authorization_confirmed: true }));
  });
  it("stop at once with the emergency stop", async () => {
    const { calls } = open("/projects/p1/checks", { ...base, ...as(all), "GET /environments/e1/load-approval": { body: approval }, "DELETE /environments/e1/load-approval": { status: 204 } });
    await userEvent.click(await screen.findByRole("button", { name: "Emergency stop" }));
    await waitFor(() => expect(calls.some((c) => c.method === "DELETE" && c.path === "/environments/e1/load-approval")).toBe(true));
  });
  it("offer no approval, database or sharing buttons to someone who may not use them", async () => {
    open("/projects/p1/checks", { ...base, ...as(["projects:read"]) });
    expect(await screen.findByText(/not approved for Staging/)).toBeVisible();
    for (const name of ["Approve", "Add", "Allow", "Edit", "Start chosen checks"]) expect(screen.queryByRole("button", { name })).toBeNull();
  });
});

describe("checks", () => {
  it("say why one is not ready, and name the service that gets package names", async () => {
    open("/projects/p1/checks", { ...base, ...as(all) });
    expect(await screen.findByText(/: Load tests are not approved for this environment/)).toBeVisible();
    expect(screen.getByRole("checkbox", { name: "Run it now: Load test" })).toBeDisabled();
    expect(screen.getByText("api.osv.dev")).toBeVisible();
  });
  it("never keep the connection string on the page", async () => {
    let stored = false;
    const secret = "postgresql://reader:hunter22@db.example.com/shop";
    open("/projects/p1/checks", { ...base, ...as(all), "GET /environments/e1/database": () => (stored ? { body: { id: "d1", engine: "postgresql", tables: [], row_limit: 100000, updated_at: at } } : missing), "PUT /environments/e1/database": () => { stored = true; return { body: {} }; } });
    await userEvent.click(await screen.findByRole("button", { name: "Add" }));
    await userEvent.type(screen.getByLabelText("Connection string"), secret);
    await userEvent.click(screen.getByRole("button", { name: "Store connection" }));
    expect(await screen.findByText("Stored, never shown")).toBeVisible();
    expect(screen.queryByDisplayValue(secret)).toBeNull();
  });
  it("show a skipped check with its reason, not as passed", async () => {
    const run = { id: "r1", project_id: "p1", environment_id: "e1", kind: "checks", trigger: "manual", status: "partial", status_detail: "", needs_approval: false, pause_requested: false, cancel_requested: false, config: {}, commit_sha: null, branch: null, pull_request: null, summary: { checks: {}, compatibility: { firefox: { passed: 3, failed: 1, not_evaluated: 2 } } }, gate: {}, created_at: at, started_at: at, finished_at: at };
    open("/projects/p1/runs/r1", { "GET /test-runs/r1": { body: run }, "GET /test-runs/r1/checks": { body: [{ check: "load", status: "skipped", reason: "Load tests are not approved for this environment.", job_id: null, findings: 0, metrics: {}, evidence_ids: [] }] } });
    expect(await screen.findByText("Did not run")).toBeVisible();
    expect(screen.getByText("Load tests are not approved for this environment.")).toBeVisible();
    expect(screen.queryByText("No problems found.")).toBeNull();
    expect(screen.getByRole("row", { name: "Firefox 3 1 2" })).toBeVisible();
  });
});

describe("secrets that are shown once", () => {
  it("shows a deployment trigger's secret in the dialog, and not after it is closed", async () => {
    const trigger = { id: "t1", name: "Pipeline", environment_id: "e1", repository_id: null, url: "https://omniqa.example/hooks/t1", last_received_at: null, created_at: at };
    open("/projects/p1/connect", { ...base, ...as(all), "POST /projects/p1/deployment-triggers": { status: 201, body: { ...trigger, secret: "whs_once" } } });
    await userEvent.click(await screen.findByRole("button", { name: "Add trigger" }));
    await userEvent.type(screen.getByLabelText("Name"), "Pipeline");
    await userEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Add trigger" }));
    expect(await screen.findByText("whs_once")).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(screen.queryByText("whs_once")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Add trigger" }));
    expect(screen.queryByText("whs_once")).toBeNull();
  });
  it("shows a provisioning token once", async () => {
    open("/settings/provisioning", { ...as(all), "GET /permissions": { body: Object.fromEntries(all.map((p) => [p, p])) }, "GET /organizations/org_1/scim": { body: { base_url: "https://omniqa.example/scim/v2", tokens: [], active_users: 0, groups: 0 } }, "POST /organizations/org_1/scim/tokens": { status: 201, body: { id: "tok", token: "scim_once", token_hint: "once", created_at: at, last_used_at: null } } });
    await userEvent.click(await screen.findByRole("button", { name: "Create token" }));
    await userEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Create token" }));
    expect(await screen.findByText("scim_once")).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(screen.queryByText("scim_once")).toBeNull();
  });
});

describe("connections", () => {
  it("recommend a token for one project, and warn about a sign-in", async () => {
    const { calls } = open("/settings/integrations", { ...as(all), "POST /integrations/gitlab/token": { status: 201, body: {} } });
    await userEvent.click(await screen.findByRole("button", { name: "Connect a code host" }));
    await userEvent.selectOptions(screen.getByLabelText("Service"), "gitlab");
    expect(screen.getByRole("radio", { name: /one project \(recommended\)/ })).toBeChecked();
    await userEvent.click(screen.getByRole("radio", { name: /Sign in with GitLab/ }));
    expect(screen.getByText(/covers all repositories that your GitLab account can open/)).toBeVisible();
    await userEvent.click(screen.getByRole("radio", { name: /one project/ }));
    await userEvent.type(screen.getByLabelText("Access token"), "glpat-secret");
    await userEvent.click(screen.getByRole("button", { name: "Connect" }));
    await waitFor(() => expect(calls.find((c) => c.path === "/integrations/gitlab/token")?.body).toEqual({ token: "glpat-secret", access: "write", base_url: null }));
    expect(calls.some((c) => c.path.includes("glpat"))).toBe(false);
  });
  it("only leave for a safe address", () => {
    expect(() => leave("javascript:alert(1)")).toThrow("not safe");
    expect(() => leave("http://pay.example/x")).toThrow("not safe");
  });
  it("keep every trigger of the quality gate when it is saved", async () => {
    const gate = { critical_scenarios_pass: true, no_open_critical_findings: true, no_new_high_security_findings: false, api_contract_tests_pass: false, no_regressions: true, require_complete_run: false, max_open_high_findings: null, min_feature_coverage_percent: null, environment_id: null, triggers: { pull_request: true, commit: true, deployment: false, fork_pull_request: false } };
    const { calls } = open("/projects/p1/settings", { ...base, ...as(all), "GET /projects/p1/quality-gate": { body: gate }, "PUT /projects/p1/quality-gate": { body: gate } });
    await userEvent.click(await screen.findByRole("button", { name: "Save quality gate" }));
    await waitFor(() => expect((calls.find((c) => c.method === "PUT")?.body as typeof gate).triggers).toEqual(gate.triggers));
  });
});

describe("issues", () => {
  const finding = { id: "f1", project_id: "p1", title: "Broken", classification: "confirmed_bug", severity: "high", confidence: "high", evidence_level: "deterministic", status: "open", description: "", expected: "", actual: "", reproduction: [], reproduced_count: 1, attempted_count: 1, source_refs: [], root_cause: {}, remediation: "", dismiss_reason: "", page_url: "", scenario_id: null, first_run_id: null, last_run_id: null, assignee_id: null, commit_sha: null, application_version: null, created_at: at, evidence: [] };
  const issue = { id: "i1", finding_id: "f1", integration_id: "t1", key: "SHOP-1", url: "javascript:alert(1)", remote_status: "To do", remote_state: "open", last_error: "", synced_at: at, created_at: at };
  it("do not link to an unsafe address", async () => {
    open("/projects/p1/findings/f1", { "GET /findings/f1": { body: finding }, "GET /findings/f1/issues": { body: page(issue) } });
    expect(await screen.findByText("SHOP-1")).toBeVisible();
    expect(screen.queryByRole("link", { name: "SHOP-1" })).toBeNull();
  });
});

describe("import", () => {
  it("lists what was skipped and why", async () => {
    const { calls } = open("/projects/p1/scenarios", { "POST /projects/p1/scenarios/import": { status: 201, body: { scenario_ids: ["s1"], unchanged: 0, skipped: [{ name: "Log in", reason: "Sign-in requests are left out. Add a test account instead" }] } } });
    await userEvent.click(await screen.findByRole("button", { name: "Import requests" }));
    await userEvent.upload(screen.getByLabelText("File"), new File(['{"item": []}'], "shop.json", { type: "application/json" }));
    submit("Import");
    expect(await screen.findByText("Sign-in requests are left out. Add a test account instead")).toBeVisible();
    expect(screen.getByText(/1 draft scenario created/)).toBeVisible();
    expect(calls.find((c) => c.path.endsWith("/import"))?.body).toMatchObject({ document: { item: [] }, format: "auto", role: null, variables: {} });
  });
});

describe("reports and billing", () => {
  it("mark inferred values, and show a missing one as a dash", async () => {
    const section = { key: "s", title: "Totals", basis: "measured", note: "", figures: [{ key: "a", label: "Passed", value: null, unit: "%", basis: "measured", note: "" }, { key: "b", label: "Likely causes", value: 2, unit: "", basis: "inferred", note: "" }], columns: [], rows: [], total: 0, truncated: false };
    open("/projects/p1/reports/period?kind=defects", { "GET /projects/p1/reports/defects": { body: { kind: "defects", title: "Defects", generated_at: at, period: { from: at, to: at }, sections: [section], limits: ["Only what was tested."] } } });
    expect((await screen.findByText("Passed")).parentElement).toHaveTextContent("–");
    expect(screen.getByText(/Likely causes/)).toHaveTextContent("Inferred");
  });
  const plans = page({ key: "free", name: "Free", price_inr: 0, limits: {}, features: [] }, { key: "startup", name: "Startup", price_inr: 4999, limits: {}, features: [] });
  const sub = { plan: "free", status: "active", period_end: null, spending_cap_inr: null, next_plan: null, change_at: null, past_due_since: null, payment_provider: "stripe" };
  const usage = { period_start: at, period_end: at, plan: "free", meters: [], overage_inr: 0, spending_cap_inr: null, counts: {}, count_limits: {} };
  const billing = { ...as(all), "GET /usage": { body: usage }, "GET /billing/plans": { body: plans }, "GET /billing/subscription": { body: sub } };
  it("refuse to open a payment page at an unsafe address", async () => {
    open("/settings/usage", { ...billing, "POST /billing/checkout": { body: { payment_id: "pay_1", checkout_url: "http://pay.example/x" } } });
    await userEvent.click(await screen.findByRole("button", { name: "Choose" }));
    await userEvent.click(screen.getByRole("button", { name: "Continue to payment" }));
    expect(await screen.findByText(/not safe to open/)).toBeVisible();
  });
  it("do not call a payment paid before the provider confirms it", async () => {
    let status = "open";
    const payment = () => ({ body: { id: "pay_1", invoice_id: "inv_1", provider: "stripe", amount_paise: 499900, status, paid_at: null, detail: "" } });
    open("/settings/usage?payment=pay_1", { ...billing, "GET /billing/payments/pay_1": payment, "POST /billing/payments/pay_1/refresh": payment });
    expect(await screen.findByText("Not confirmed yet")).toBeVisible();
    status = "paid";
    await userEvent.click(await screen.findByRole("button", { name: "Check again" }));
    expect(await screen.findByText("Paid")).toBeVisible();
  });
  it("say when runs stop because of an overdue invoice", async () => {
    open("/settings/usage", { ...billing, "GET /billing/subscription": { body: { ...sub, plan: "startup", status: "suspended", past_due_since: at } } });
    expect(await screen.findByRole("alert")).toHaveTextContent("New runs are stopped until it is paid.");
  });
  it("show the estimate as an estimate before a run", async () => {
    open("/projects/p1/runs", { ...base, "GET /usage/projects/p1/estimate": { body: { basis: "budget", runs: 0, explanation: "Not a forecast.", meters: [], typical_cost_inr: null, high_cost_inr: 12, exceeded: ["browser_seconds"] } } });
    await userEvent.click(await screen.findByRole("button", { name: "Start a run" }));
    expect(await screen.findByText(/^Estimate: at most/)).toBeVisible();
    expect(screen.getByText(/this run would be refused/)).toBeVisible();
  });
});

describe("repair, test data and maintenance", () => {
  it("does not call a fix proven when the original failure was not repeated", async () => {
    const repair = { id: "rp1", project_id: "p1", finding_id: "f1", repository_id: "repo", base_commit: "abcdef1234567", status: "verified", strategy: "Fix it", patch: "", author: "llm", warnings: [], confidence: "medium", branch: null, pull_request_url: "javascript:alert(1)", created_at: at, suggested_test: null, verifications: [{ id: "v1", ok: true, created_at: at, result: { original_failure: "not_repeated", reason: "The original failure was not repeated." } }] };
    open("/projects/p1/repairs/rp1", { "GET /repair-proposals/rp1": { body: repair }, "GET /findings/f1": { body: { id: "f1", title: "Broken", severity: "high", confidence: "high", root_cause: {} } } });
    expect(await screen.findByText("Not repeated")).toBeVisible();
    expect(screen.getByText("The original failure was not repeated.")).toBeVisible();
    expect(screen.queryByRole("link", { name: "Open the pull request" })).toBeNull();
  });
  it("previews values without storing them", async () => {
    const { calls } = open("/projects/p1/test-data", { "POST /projects/p1/test-data/preview": { body: { rows: [{ full_name: "Ada Novak" }] } } });
    await userEvent.click(await screen.findByRole("button", { name: "Add test data" }));
    await userEvent.click(screen.getByRole("button", { name: "Preview" }));
    expect(await screen.findByText("Ada Novak")).toBeVisible();
    expect(calls.filter((c) => c.method === "POST").map((c) => c.path)).toEqual(["/projects/p1/test-data/preview"]);
  });
  it("approves a changed step only after a review", async () => {
    const s = { id: "m1", scenario: { id: "s1", title: "Buy" }, scenario_version: 1, step_index: 1, run_id: null, blocked_runs: 3, page_route: "/cart", old_target: { role: "button", name: "Buy" }, new_target: { role: "button", name: "Order" }, score: 0.82, reason: "Same place", status: "pending", decided_by: null, created_at: at };
    const { calls } = open("/projects/p1/maintenance", { "GET /projects/p1/maintenance-suggestions": { body: page(s) }, "GET /projects/p1/ownership-rules": { body: { text: "", rules: 0 } }, "POST /maintenance-suggestions/m1/approve": { body: s } });
    await userEvent.click(await screen.findByRole("button", { name: "Review" }));
    await userEvent.click(screen.getByRole("button", { name: "Approve change" }));
    await waitFor(() => expect(calls.find((c) => c.method === "POST")?.body).toEqual({ target: null }));
  });
});

describe("mobile", () => {
  const app = { id: "a1", project_id: "p1", name: "Shop app", kind: "android", created_at: at };
  it("says that a local agent is needed", async () => {
    open("/projects/p1/connect", { ...base, ...as(all) });
    await userEvent.click(await screen.findByRole("button", { name: /Mobile application/ }));
    expect(await screen.findByText(/That machine needs a local agent/)).toBeVisible();
  });
  it("uploads a build as a form", async () => {
    const { calls } = open("/projects/p1/connect", { ...base, ...as(all), "GET /projects/p1/applications": { body: page(app) }, "POST /projects/p1/mobile/builds": { status: 201, body: {} } });
    await userEvent.click(await screen.findByRole("button", { name: "Upload build" }));
    await userEvent.upload(screen.getByLabelText("File"), new File(["x"], "shop.apk"));
    submit("Upload");
    await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.path === "/projects/p1/mobile/builds")).toBe(true));
    const [, init] = vi.mocked(fetch).mock.calls.find(([, i]) => i?.method === "POST")!;
    expect((init!.body as FormData).get("application_id")).toBe("a1");
    expect(new Headers(init!.headers).get("Content-Type")).toBeNull();
  });
});
