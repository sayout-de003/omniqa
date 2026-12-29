import AxeBuilder from "@axe-core/playwright";
import { expect, type Page, test } from "@playwright/test";

/** The built dashboard against canned API answers. The real API is covered by tests/acceptance. */
const at = "2026-01-01T00:00:00Z";
const finding = { id: "f1", project_id: "p1", title: "Search fails for an empty query", classification: "confirmed_bug", severity: "high", confidence: "high", evidence_level: "deterministic", status: "open", created_at: at };
const node = (id: string, kind: string, status = "observed") => ({ id, kind, key: id, label: `${kind} ${id}`, origin: "ui", confidence: "high", status, commit_sha: null, application_version: null, evidence_id: null, data: {}, last_observed_at: at });
const answers: Record<string, unknown> = {
  "/auth/me": { user: { id: "u1", email: "a@example.com", name: "Ada", email_verified_at: at }, session: { method: "password", limited_to_organization_id: null, mfa: true, step_up_until: null }, organizations: [{ id: "org_1", name: "Acme", slug: "acme", role: "owner", access: "ok", permissions: ["org:read", "projects:read", "projects:write", "runs:execute", "findings:write", "reports:read", "scenarios:write"] }] },
  "/projects": { items: [{ id: "p1", name: "Shop", state: "ready", autonomy: "test", updated_at: at, created_at: at }], next_cursor: null },
  "/projects/p1": { id: "p1", name: "Shop", state: "ready", autonomy: "test", updated_at: at, created_at: at },
  "/projects/p1/overview": { features_by_status: { observed: 4 }, features_without_scenarios: 1, scenarios_by_state: { approved: 6 }, open_findings_by_severity: { high: 1 }, confirmed_open_findings: 1, environments: [{ id: "e1", name: "Staging", state: "ready", state_detail: "" }], repositories: [], recent_commits: [] },
  "/projects/p1/trends": [{ run_id: "r1", finished_at: at, status: "completed", branch: null, commit_sha: null, executions: { passed: 5, failed: 1, flaky: 0, blocked: 0, total: 6 }, gate_passed: false }],
  "/projects/p1/findings": { items: [finding], next_cursor: null },
  "/projects/p1/questions": { items: [{ id: "q1", project_id: "p1", rule_id: null, text: "May an order be free?", why: "Limits of discounts", options: ["Yes", "No"], status: "open", answer: "No", created_at: at }], next_cursor: null },
  "/projects/p1/rules": { items: [{ id: "b1", kind: "statement", statement: "An order is never free.", provenance: "inferred", status: "proposed", confidence: "medium", source_refs: [{ kind: "agent", path: "README.md", line_start: 3, basis: "Discounts" }], conflicts: [], last_result: "not_tested", created_at: at }], next_cursor: null },
  "/projects/p1/environments": { items: [{ id: "e1", project_id: "p1", name: "Staging", base_url: "https://staging.example.com", application_id: null, allowed_hosts: ["staging.example.com"], allowed_apps: [], is_production: false, allow_destructive: false, allow_security_active: false, agent_id: null, openapi_url: null, state: "ready", state_detail: "", created_at: at }], next_cursor: null },
  "/projects/p1/checks": { share_dependencies: false, load: { profile: "smoke", requests: [{ method: "GET", path: "/", weight: 1 }], role: null, users: 5, seconds: 30, thresholds: { p95_ms: 500, error_rate: null, min_rps: null } }, checks: [
    { key: "load", name: "Load test", description: "Sends many requests to the application.", enabled: false, ready: true, reason: "" }, { key: "dependencies", name: "Vulnerable packages", description: "Compares package versions.", enabled: false, ready: false, reason: "Allow sending package names first." }] },
  "/environments/e1/database": { id: "d1", engine: "postgresql", tables: [], row_limit: 100000, updated_at: at },
  "/environments/e1/load-approval": { environment_id: "e1", base_url: "https://staging.example.com", max_users: 10, max_requests_per_second: 20, max_seconds: 60, valid: true, approved_by: "u1", updated_at: at },
  "/projects/p1/ownership-rules": { text: "", rules: 0 },
  "/projects/p1/reports/release": { kind: "release", title: "Release readiness", generated_at: at, period: { from: at, to: at }, limits: ["Results cover only what was tested."], sections: [{ key: "gate", title: "Quality gate", basis: "measured", note: "", figures: [{ key: "gate", label: "Quality gate", value: "passed", unit: "", basis: "measured", note: "" }], columns: [{ key: "rule", label: "Rule" }, { key: "basis", label: "Basis" }], rows: [{ rule: "No regressions", basis: "inferred" }], total: 1, truncated: false }] },
  "/quality-summary/weekly": { week: "2025-W52", from: at, to: at, projects: [{ id: "p1", name: "Shop", runs: 2, gate_passed: 1, gate_failed: 1, tests_passed: 5, tests_evaluated: 6, pass_percent: 83.3, previous_pass_percent: null, scenarios_newly_failing: 1, new_findings: 1, verified_fixed: 0, open_findings: { high: 1 }, repairs_merged: 0 }] },
  "/organizations/org_1/reports/quality": { kind: "quality", title: "Quality", generated_at: at, period: { from: at, to: at }, limits: [], sections: [] },
  "/auth/mfa/verify": { id: "u1", email: "a@example.com", name: "Ada" },
  "/projects/p1/architecture-graph": { nodes: [node("a", "feature"), node("b", "page"), node("c", "endpoint", "inferred")], edges: [{ id: "x", from_id: "a", to_id: "b", kind: "has", origin: "ui", confidence: "high", status: "observed", evidence_id: null }] },
};
async function mock(page: Page) {
  await page.route("**/api/v1/**", (route) => {
    const path = new URL(route.request().url()).pathname.replace("/api/v1", "");
    return route.fulfill({ json: answers[path] ?? { items: [], next_cursor: null } });
  });
}

const screens: [string, string][] = [["/", "Acme"], ["/projects/p1", "Shop"], ["/projects/p1/findings", "Findings"], ["/projects/p1/graph", "Architecture"], ["/projects/p1/scenarios/new", "Write a scenario"], ["/sign-in", "Sign in"],
  ["/projects/p1/checks", "Checks"], ["/projects/p1/knowledge", "Rules and questions"], ["/projects/p1/connect", "Connections"], ["/projects/p1/test-data", "Test data"], ["/projects/p1/maintenance", "Maintenance"], ["/projects/p1/visual", "Visual baselines"], ["/projects/p1/reports/period", "Report for a period"], ["/quality", "Quality"], ["/test", "Test an app"], ["/computer", "This computer"], ["/settings/integrations", "Organization"]];
for (const scheme of ["light", "dark"] as const)
  for (const [path, title] of screens)
    test(`${path} in ${scheme}: loads, fits the screen, passes axe`, async ({ page }) => {
      const errors: string[] = [];
      page.on("pageerror", (e) => errors.push(e.message));
      await page.emulateMedia({ colorScheme: scheme });
      await mock(page);
      await page.goto(path);
      await expect(page.getByRole("heading", { level: 1, name: title })).toBeVisible();
      await expect(page.getByRole("status").filter({ hasText: "Loading" })).toHaveCount(0);
      expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(0);
      const { violations } = await new AxeBuilder({ page }).withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"]).analyze();
      expect(violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target).join(" | ")}`)).toEqual([]);
      expect(errors).toEqual([]);
    });

test("the map works with the keyboard", async ({ page }) => {
  await mock(page);
  await page.goto("/projects/p1/graph");
  await page.getByRole("button", { name: /^Feature: feature a/ }).focus();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("heading", { level: 3, name: "feature a" })).toBeVisible();
});

test("sign-in asks for the second step and then opens the page", async ({ page }) => {
  await mock(page);
  let signedIn = false;
  await page.route("**/api/v1/auth/me", (route) => (signedIn ? route.fulfill({ json: answers["/auth/me"] }) : route.fulfill({ status: 401, json: { error: { code: "unauthenticated", message: "Sign in to continue" } } })));
  await page.route("**/api/v1/auth/login", (route) => route.fulfill({ status: 202, json: { mfa_required: true, challenge: "ch_1", methods: ["totp"] } }));
  await page.route("**/api/v1/auth/mfa/verify", (route) => { signedIn = true; return route.fulfill({ json: answers["/auth/mfa/verify"] }); });
  await page.goto("/sign-in");
  await page.getByLabel("Email").fill("a@example.com");
  await page.getByLabel("Password").fill("correct horse");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await expect(page.getByRole("heading", { name: "One more step" })).toBeVisible();
  await page.getByLabel("Code").fill("123456");
  await page.getByRole("button", { name: "Sign in", exact: true }).click();
  await expect(page.getByRole("heading", { level: 1, name: "Acme" })).toBeVisible();
});

test("the emergency stop is one click", async ({ page }) => {
  await mock(page);
  const sent = page.waitForRequest((r) => r.method() === "DELETE" && r.url().endsWith("/environments/e1/load-approval"));
  await page.goto("/projects/p1/checks");
  await page.getByRole("button", { name: "Emergency stop" }).click();
  await sent;
});

test("what a person may not do is not offered", async ({ page }) => {
  await mock(page);
  await page.goto("/projects/p1/checks");
  await expect(page.getByRole("heading", { name: "Approval for load tests" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Change" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Allow" })).toHaveCount(0);
});
