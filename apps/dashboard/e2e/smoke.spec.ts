import AxeBuilder from "@axe-core/playwright";
import { expect, type Page, test } from "@playwright/test";

/** The built dashboard against canned API answers. The real API is covered by tests/acceptance. */
const at = "2026-01-01T00:00:00Z";
const finding = { id: "f1", project_id: "p1", title: "Search fails for an empty query", classification: "confirmed_bug", severity: "high", confidence: "high", evidence_level: "deterministic", status: "open", created_at: at };
const node = (id: string, kind: string, status = "observed") => ({ id, kind, key: id, label: `${kind} ${id}`, origin: "ui", confidence: "high", status, commit_sha: null, application_version: null, evidence_id: null, data: {}, last_observed_at: at });
const answers: Record<string, unknown> = {
  "/auth/me": { user: { id: "u1", email: "a@example.com", name: "Ada", email_verified_at: at }, organizations: [{ id: "org_1", name: "Acme", slug: "acme", role: "owner", permissions: ["org:read", "projects:read", "projects:write", "runs:execute", "findings:write", "reports:read", "scenarios:write"] }] },
  "/projects": { items: [{ id: "p1", name: "Shop", state: "ready", autonomy: "test", updated_at: at, created_at: at }], next_cursor: null },
  "/projects/p1": { id: "p1", name: "Shop", state: "ready", autonomy: "test", updated_at: at, created_at: at },
  "/projects/p1/overview": { features_by_status: { observed: 4 }, features_without_scenarios: 1, scenarios_by_state: { approved: 6 }, open_findings_by_severity: { high: 1 }, confirmed_open_findings: 1, environments: [{ id: "e1", name: "Staging", state: "ready", state_detail: "" }], repositories: [], recent_commits: [] },
  "/projects/p1/trends": [{ run_id: "r1", finished_at: at, status: "completed", branch: null, commit_sha: null, executions: { passed: 5, failed: 1, flaky: 0, blocked: 0, total: 6 }, gate_passed: false }],
  "/projects/p1/findings": { items: [finding], next_cursor: null },
  "/projects/p1/architecture-graph": { nodes: [node("a", "feature"), node("b", "page"), node("c", "endpoint", "inferred")], edges: [{ id: "x", from_id: "a", to_id: "b", kind: "has", origin: "ui", confidence: "high", status: "observed", evidence_id: null }] },
};
async function mock(page: Page) {
  await page.route("**/api/v1/**", (route) => {
    const path = new URL(route.request().url()).pathname.replace("/api/v1", "");
    return route.fulfill({ json: answers[path] ?? { items: [], next_cursor: null } });
  });
}

const screens: [string, string][] = [["/", "Acme"], ["/projects/p1", "Shop"], ["/projects/p1/findings", "Findings"], ["/projects/p1/graph", "Architecture"], ["/projects/p1/scenarios/new", "Write a scenario"], ["/sign-in", "Sign in"]];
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
