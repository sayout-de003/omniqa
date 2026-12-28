import { describe, expect, it } from "vitest";
import { period, reportValue } from "../src/lib/report";
import { reference, toFields, toRows } from "../src/lib/test-data";
import { argv, asTree, keyValues, showArgv } from "../src/lib/values";
import { runConfig } from "../src/components/start-run";
import { viewName } from "../src/pages/visual";

describe("commands and variables", () => {
  it("splits a command, and shows it again as the same command", () => {
    const args = ["node", "server.js", "--name", "two words", "", 'say "hi"'];
    expect(argv(`node server.js  --name "two words" "" 'say "hi"'`)).toEqual(args);
    expect(argv(showArgv(args))).toEqual(args);
    expect(() => argv('echo "open')).toThrow("quote");
  });
  it("reads name=value lines, and names the line that is wrong", () => {
    expect(keyValues("A=1\n\n URL = http://x?a=b ")).toEqual({ A: "1", URL: "http://x?a=b" });
    expect(() => keyValues("A=1\nnonsense")).toThrow("nonsense");
  });
});

describe("feature tree", () => {
  const f = (id: string, parent_id: string | null = null) => ({ id, parent_id });
  it("puts children below their parent and never drops a feature", () => {
    expect(asTree([f("child", "area"), f("area"), f("lost", "not loaded")]).map((t) => [t.item.id, t.depth])).toEqual([["area", 0], ["child", 1], ["lost", 0]]);
    expect(asTree([f("a", "b"), f("b", "a")]).map((t) => t.item.id).sort()).toEqual(["a", "b"]);
  });
});

describe("report values", () => {
  it("shows an unknown value as a dash, and a real zero as zero", () => {
    expect(reportValue(null, "%")).toBe("–");
    expect(reportValue(0, "%")).toBe("0%");
    expect(reportValue("not_evaluated", "", "status")).toBe("Not evaluated");
    expect(reportValue("/a_b.c", "", "route")).toBe("/a_b.c");
  });
  it("includes the whole last day", () => {
    expect(period("2026-01-01", "2026-01-31")).toEqual({ from: "2026-01-01T00:00:00Z", to: "2026-02-01T00:00:00.000Z" });
    expect(period("", "")).toEqual({ from: undefined, to: undefined });
  });
});

describe("test data", () => {
  it("keeps the content through the form", () => {
    const fields = { sku: "A-1", price: 9.5, open: true, gone: false, note: null, email: { generate: { kind: "email" } }, amount: { generate: { kind: "decimal", min: 1, max: 5, digits: 3 } }, size: { generate: { kind: "choice", options: ["S", "M"] } }, order: { generate: { kind: "pattern", pattern: "ORD-##" } } };
    expect(toFields(toRows(fields))).toEqual(fields);
  });
  it("refuses two fields with one name", () => {
    expect(() => toFields([...toRows({ a: "1" }), ...toRows({ a: "2" })])).toThrow("twice");
  });
  it("writes the reference of a persona without its name", () => {
    expect(reference("persona", "buyer", "email")).toBe("{{data.persona.email}}");
    expect(reference("template", "customers", "email")).toBe("{{data.customers.email}}");
  });
});

describe("run options", () => {
  const form = (entries: [string, string][]) => { const f = new FormData(); entries.forEach(([k, v]) => f.append(k, v)); return f; };
  it("sends only what was chosen", () => {
    expect(runConfig(form([["mode", "autonomous"]]), true)).toEqual({});
    expect(runConfig(form([]), false, ["s1"])).toEqual({ scenario_ids: ["s1"] });
  });
  it("sends focus, browsers and picture options", () => {
    expect(runConfig(form([["mode", "targeted"], ["urls", "/cart\n"], ["feature", "f1"], ["browser", "firefox"], ["most", "5"], ["theme", "dark"], ["components", "#menu"]]), true)).toEqual({
      exploration_mode: "targeted", focus_urls: ["/cart"], focus_features: ["f1"], compatibility: { browsers: ["firefox"], max_scenarios: 5 }, visual: { themes: ["light", "dark"], components: ["#menu"], reduced_motion: false },
    });
  });
});

it("names the view of a picture", () => expect(viewName("1280x720;dark;c-ab12")).toBe("1280 × 720, dark, one component"));
