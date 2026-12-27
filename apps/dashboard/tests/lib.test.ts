import { describe, expect, it } from "vitest";
import { ApiError, parseSse, url } from "../src/api/client";
import type { Graph, GraphNode } from "../src/api/types";
import { parseDiff } from "../src/lib/diff";
import { around, layout } from "../src/lib/graph";
import { newAction, newAssertion, newSpec, problems } from "../src/lib/scenario";
import { safeNext } from "../src/pages/auth";

describe("server-sent events", () => {
  it("returns whole messages and keeps the unfinished rest", () => {
    const { messages, rest } = parseSse('retry: 2000\n\n: keep-alive\n\nid: 7\nevent: log\ndata: {"a":1}\n\nid: 8\nda');
    expect(messages).toEqual([{ id: "7", event: "log", data: '{"a":1}' }]);
    expect(rest).toBe("id: 8\nda");
  });
  it("joins data lines and accepts CRLF", () => {
    expect(parseSse("data: a\r\ndata: b\r\n\r\n").messages[0].data).toBe("a\nb");
  });
});

describe("diff", () => {
  it("numbers lines and does not mistake content for file headers", () => {
    const [f, ...more] = parseDiff("--- a/x.sql\n+++ b/x.sql\n@@ -1,3 +1,3 @@\n one\n--- old comment\n+++ new comment\n three\n");
    expect(more).toEqual([]);
    expect([f.path, f.status, f.added, f.removed]).toEqual(["x.sql", "modified", 1, 1]);
    expect(f.hunks[0].lines.map((l) => [l.kind, l.old, l.new, l.text])).toEqual([["ctx", 1, 1, "one"], ["del", 2, null, "-- old comment"], ["add", null, 2, "++ new comment"], ["ctx", 3, 3, "three"]]);
  });
  it("handles new files, deleted files and a missing final newline", () => {
    const f = parseDiff("--- /dev/null\n+++ b/n.py\n@@ -0,0 +1 @@\n+x\n\\ No newline at end of file\n--- a/o.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-y\n");
    expect(f.map((x) => [x.path, x.status, x.added, x.removed])).toEqual([["n.py", "added", 1, 0], ["o.py", "deleted", 0, 1]]);
  });
});

const node = (id: string, kind: string) => ({ id, kind, key: id, label: id } as GraphNode);
const edge = (from_id: string, to_id: string) => ({ id: `${from_id}-${to_id}`, from_id, to_id } as Graph["edges"][0]);

describe("graph", () => {
  const g: Graph = { nodes: [node("f", "feature"), node("p", "page"), node("e", "endpoint"), node("z", "model"), node("odd", "new_kind")], edges: [edge("f", "p"), edge("p", "e"), edge("e", "z")] };
  it("keeps only neighbours within the depth, in both directions", () => {
    expect(around(g, "e", 1).nodes.map((n) => n.id)).toEqual(["p", "e", "z"]);
    expect(around(g, "f", 2).edges).toHaveLength(2);
  });
  it("gives each kind a column, unknown kinds last, and reports what it leaves out", () => {
    const l = layout(g);
    expect(l.kinds).toEqual(["feature", "page", "endpoint", "model", "new_kind"]);
    expect(layout({ nodes: Array.from({ length: 75 }, (_, i) => node(`n${i}`, "page")), edges: [] }).hidden).toBe(15);
  });
});

describe("scenario checks", () => {
  it("accepts a complete scenario and names what is missing", () => {
    const s = { ...newSpec(), title: "Open home" };
    expect(problems(s)).toEqual([]);
    const bad = { ...s, steps: [{ title: "", do: { ...newAction("fill"), target: {} }, assertions: [newAssertion("text_visible")] }] };
    expect(problems(bad)).toEqual(["Step 1: add a title.", "Step 1: say which element.", "Step 1, check 1: fill in “Text”."]);
  });
});

it("only follows redirects inside this site", () => {
  expect(safeNext("/projects/1?a=b")).toBe("/projects/1?a=b");
  for (const v of ["//evil.example", "/\\evil.example", "https://evil.example", "javascript:alert(1)", null]) expect(safeNext(v)).toBe("/");
});

it("builds URLs without empty parameters and maps field errors", () => {
  expect(url("/x", { a: "", b: null, c: 0, d: "é" })).toBe("/api/v1/x?c=0&d=%C3%A9");
  expect(new ApiError(422, "invalid", "x", "", [{ loc: ["body", "email"], message: "bad" }]).fields).toEqual({ email: "bad" });
});
