import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { open, page } from "./helpers";

const finding = {
  id: "f1", project_id: "p1", title: "Search returns an error", classification: "unverified", severity: "critical", confidence: "low", evidence_level: "ai_interpretation", status: "open",
  description: "", expected: "Results", actual: "500", reproduction: ["Open search"], reproduced_count: 0, attempted_count: 0, source_refs: [], root_cause: { text: "Maybe a null value", evidence_level: "ai_interpretation", confidence: "low" }, remediation: "", dismiss_reason: "", page_url: "", scenario_id: null, first_run_id: null, last_run_id: null, assignee_id: null, commit_sha: null, application_version: null, created_at: "2026-01-01T00:00:00Z",
  evidence: [{ id: "ev_html", type: "dom_snapshot", label: "Page source", mime_type: "text/html", run_id: null, created_at: "2026-01-01T00:00:00Z" }],
};

describe("session", () => {
  it("sends a signed-out visitor to sign in and remembers the page", async () => {
    const { router } = open("/projects/p1/runs?status=failed", { "GET /auth/me": { status: 401, body: { error: { code: "unauthenticated", message: "Sign in to continue" } } } });
    await screen.findByRole("heading", { name: "Sign in" });
    expect(router.state.location.search).toBe(`?next=${encodeURIComponent("/projects/p1/runs?status=failed")}`);
  });
  it("shows the server's message when sign-in fails", async () => {
    open("/sign-in", { "POST /auth/login": { status: 401, body: { error: { code: "invalid_credentials", message: "Wrong email or password." } } } });
    await userEvent.type(screen.getByLabelText("Email"), "a@example.com");
    await userEvent.type(screen.getByLabelText("Password"), "nope");
    await userEvent.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Wrong email or password.");
  });
});

describe("states", () => {
  it("explains an empty list", async () => {
    open("/projects/p1/runs");
    expect(await screen.findByText("No runs")).toBeVisible();
  });
  it("shows an error with the request id and can retry", async () => {
    let broken = true;
    open("/projects/p1/findings", { "GET /projects/p1/findings": () => (broken ? { status: 500, body: { error: { code: "internal", message: "Something went wrong on our side.", request_id: "req_9" } } } : { body: page(finding) }) });
    expect(await screen.findByText("req_9")).toBeVisible();
    broken = false;
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("link", { name: finding.title })).toBeVisible();
  });
});

describe("findings", () => {
  it("shows confidence apart from severity and marks AI interpretation", async () => {
    open("/projects/p1/findings/f1", { "GET /findings/f1": { body: finding } });
    await screen.findByRole("heading", { level: 1, name: finding.title });
    expect(screen.getByText("Severity:", { exact: false }).parentElement).toHaveTextContent("Critical");
    expect(screen.getAllByText("Low").length).toBeGreaterThan(0);
    expect(screen.getAllByText("AI interpretation, not verified").length).toBeGreaterThanOrEqual(2);
    expect(screen.getByText("OmniQA has not tried to reproduce this yet.")).toBeVisible();
  });
  it("keeps the AI explanation apart from the established cause", async () => {
    const root_cause = { text: "The handler raised KeyError", evidence_level: "runtime", confidence: "high", basis: [], hypothesis: { text: "The query may be empty", confidence: "low", suspects: [{ path: "app/search.py", line: 12, reason: "reads q" }] } };
    open("/projects/p1/findings/f1", { "GET /findings/f1": { body: { ...finding, classification: "confirmed_bug", evidence_level: "runtime", root_cause } } });
    const section = (await screen.findByRole("heading", { name: "Possible explanation" })).parentElement!;
    expect(section).toHaveTextContent("AI interpretation, not verified");
    expect(section).toHaveTextContent("app/search.py:12");
    expect(section).not.toHaveTextContent("KeyError");
  });
  it("never renders or fetches captured HTML", async () => {
    const { calls } = open("/projects/p1/findings/f1", { "GET /findings/f1": { body: finding }, "GET /evidence/ev_html": { body: { ...finding.evidence[0], size: 10, sha256: "a".repeat(64), redaction_status: "original" } } });
    await userEvent.click(await screen.findByRole("button", { name: "Page source" }));
    expect(await screen.findByText(/not shown here/)).toBeVisible();
    expect(document.querySelector("iframe")).toBeNull();
    expect(calls.some((c) => c.path.endsWith("/content"))).toBe(false);
  });
});

describe("runs", () => {
  const run = { id: "r1", project_id: "p1", environment_id: "e1", kind: "full", trigger: "manual", status: "running", status_detail: "", needs_approval: false, pause_requested: false, cancel_requested: false, config: {}, commit_sha: null, branch: null, pull_request: null, summary: {}, gate: {}, created_at: "2026-01-01T00:00:00Z", started_at: "2026-01-01T00:00:00Z", finished_at: null };
  it("follows the live timeline and stops the run with the CSRF and organization headers", async () => {
    const event = { id: 5, type: "step.observed", message: "Opened /cart", data: {}, at: "2026-01-01T00:00:01Z" };
    const { calls } = open("/projects/p1/runs/r1", {
      "GET /test-runs/r1": { body: run },
      "GET /test-runs/r1/events": () => ({ response: new Response(`id: 5\nevent: step.observed\ndata: ${JSON.stringify(event)}\n\nevent: end\ndata: {}\n\n`) }),
      "POST /test-runs/r1/cancel": { body: { ...run, cancel_requested: true } },
    });
    expect(await within(await screen.findByRole("log")).findByText("Opened /cart")).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Stop run" }));
    await waitFor(() => expect(calls.some((c) => c.path === "/test-runs/r1/cancel")).toBe(true));
    const c = calls.find((x) => x.path === "/test-runs/r1/cancel")!;
    expect(c.headers.get("X-OmniQA-CSRF")).toBe("1");
    expect(c.headers.get("X-Organization-Id")).toBe("org_1");
  });
  it("shows no number for counts that were not measured", async () => {
    open("/projects/p1/runs/r1", { "GET /test-runs/r1": { body: run }, "GET /test-runs/r1/events": () => ({ response: new Response("event: end\ndata: {}\n\n") }) });
    const label = await screen.findByText("Passed");
    expect(label.nextElementSibling).toHaveTextContent("–");
  });
});

describe("scenario editor", () => {
  it("lists what to fix, then sends the scenario", async () => {
    const { calls } = open("/projects/p1/scenarios/new", { "POST /projects/p1/scenarios": { status: 201, body: { id: "s1" } } });
    await userEvent.click(await screen.findByRole("button", { name: "Create scenario" }));
    expect(await screen.findByText("Give the scenario a title.")).toBeVisible();
    await userEvent.type(screen.getAllByLabelText("Title")[0], "Home opens");
    await userEvent.click(screen.getByRole("button", { name: "Create scenario" }));
    await waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
    expect(calls.find((c) => c.method === "POST")!.body).toMatchObject({ spec: { title: "Home opens", adapter: "browser", steps: [{ do: { action: "navigate", url: "/" } }] } });
  });
});

describe("repairs", () => {
  const repair = { id: "x1", project_id: "p1", finding_id: "f1", repository_id: "repo", base_commit: "abcdef1234567", status: "verified", strategy: "Guard the query", author: "llm", confidence: "medium", decided_by: null, branch: null, pull_request_url: null, created_at: "2026-01-01T00:00:00Z", patch: "--- a/s.py\n+++ b/s.py\n@@ -1 +1 @@\n-bad\n+good\n", verifications: [], warnings: [{ rule: "skipped_test", message: "A test is skipped.", path: "t.py", line: "", blocking: true }] };
  it("asks for a reason when there are serious warnings", async () => {
    const { calls } = open("/projects/p1/repairs/x1", { "GET /repair-proposals/x1": { body: repair }, "GET /findings/f1": { body: finding }, "POST /repair-proposals/x1/approve": { body: repair } });
    expect(await screen.findByText("good")).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "Approve" }));
    await userEvent.click(screen.getByLabelText(/I read the serious warnings/));
    await userEvent.type(screen.getByLabelText("Why is that acceptable?"), "Covered elsewhere");
    await userEvent.click(screen.getByRole("button", { name: "Approve fix" }));
    await waitFor(() => expect(calls.find((c) => c.path.endsWith("/approve"))?.body).toEqual({ acknowledge_warnings: true, reason: "Covered elsewhere" }));
  });
});
