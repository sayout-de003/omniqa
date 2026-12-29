import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { meWith, open, page } from "./helpers";

const at = "2026-01-01T00:00:00Z";
const question = { id: "q1", project_id: "p1", rule_id: null, text: "May an order be free?", why: "Limits of discounts", options: ["Yes", "No"], status: "open", answer: "", created_at: at };
const rule = { id: "b1", kind: "statement", statement: "Orders cost something.", provenance: "inferred", status: "proposed", confidence: "medium", source_refs: [{ kind: "agent", path: "README.md", line_start: 3, basis: "Discounts" }], conflicts: [], last_result: "not_tested", created_at: at };
const table = { "GET /projects/p1/questions": (c: { path: string }) => ({ body: c.path.includes("status=open") ? page(question) : page() }), "GET /projects/p1/rules": { body: page(rule) } };

describe("rules and questions", () => {
  it("saves an answer, also as a rule", async () => {
    const { calls } = open("/projects/p1/knowledge", table);
    await userEvent.click(await screen.findByRole("button", { name: "Answer" }));
    const dialog = within(screen.getByRole("dialog", { name: "Answer a question" }));
    await userEvent.click(dialog.getByRole("button", { name: "No" }));
    await userEvent.click(dialog.getByRole("checkbox", { name: /Also save it as a rule/ }));
    await userEvent.type(dialog.getByLabelText("The rule in one sentence"), "An order is never free.");
    await userEvent.click(dialog.getByRole("button", { name: "Save answer" }));
    await waitFor(() => expect(calls.find((c) => c.path === "/questions/q1/answer")?.body).toEqual({ answer: "No", rule: "An order is never free." }));
  });
  it("shows where a proposed rule comes from, and confirms it", async () => {
    const { calls } = open("/projects/p1/knowledge", table);
    expect(await screen.findByText("README.md:3")).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.path === "/projects/p1/rules/b1/confirm")).toBe(true));
  });
  it("offers no decision to those who may not decide", async () => {
    open("/projects/p1/knowledge", { ...table, "GET /auth/me": { body: meWith(["org:read", "projects:read"]) } });
    await screen.findByText("Orders cost something.");
    expect(screen.queryByRole("button", { name: /Answer|Confirm|Reject|Add a rule/ })).toBeNull();
  });
  it("shows what Claude tried on a finding", async () => {
    const review = { leaning: "not_a_defect", reason: "The account may not do this", tried: ["Signed in as admin: it works"], confidence: "high", cause: "", source_refs: [], run_id: "r1", at };
    open("/projects/p1/findings/f1", { "GET /findings/f1": { body: { id: "f1", project_id: "p1", title: "Cannot delete", classification: "potential_bug", severity: "high", confidence: "low", evidence_level: "runtime", status: "open", description: "", expected: "", actual: "", reproduction: [], reproduced_count: 0, attempted_count: 0, source_refs: [], root_cause: {}, remediation: "", dismiss_reason: "", page_url: "", scenario_id: null, first_run_id: null, last_run_id: "r2", assignee_id: null, commit_sha: null, application_version: null, created_at: at, evidence: [], verification: { reviews: [review] } } } });
    expect(await screen.findByText(/probably not a bug/)).toBeVisible();
    expect(screen.getByText("Signed in as admin: it works")).toBeVisible();
    expect(screen.getByText(/tested again since then/)).toBeVisible();
  });
});
