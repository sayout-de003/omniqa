import { describe, expect, it } from "vitest";
import { ApiError, parseSse, url } from "../src/api/client";
import type { Graph, GraphNode } from "../src/api/types";
import { parseDiff } from "../src/lib/diff";
import { around, layout } from "../src/lib/graph";
import { outside } from "../src/lib/leave";
import { correction, qr } from "../src/lib/qr";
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

describe("addresses outside OmniQA", () => {
  it("allows https, and http only on this machine", () => {
    expect(outside("https://idp.example/start?x=1")).toBe("https://idp.example/start?x=1");
    expect(outside("http://localhost:8080/a")).toBe("http://localhost:8080/a");
    for (const v of ["http://idp.example/", "javascript:alert(1)", "data:text/html,x", "/relative", "", null]) expect(outside(v)).toBeNull();
  });
});

describe("QR code", () => {
  it("computes the error correction of the standard's worked example", () => {
    expect(correction([32, 91, 11, 120, 209, 114, 220, 77, 67, 64, 236, 17, 236, 17, 236, 17], 10)).toEqual([196, 35, 39, 119, 235, 215, 231, 226, 93, 23]);
  });
  it("has the right size, finder patterns and format bits", () => {
    const rows = qr("otpauth://totp/OmniQA:someone%40example.com?secret=ABCDEFGHIJKLMNOPQRSTUVWXYZ234567&issuer=OmniQA");
    expect(rows).toHaveLength(37); // version 5: 97 bytes do not fit in version 4 (78)
    const finder = ["1111111", "1000001", "1011101", "1011101", "1011101", "1000001", "1111111"];
    const text = (y: number, x: number, n: number) => rows[y].slice(x, x + n).map(Number).join("");
    for (const [x, y] of [[0, 0], [30, 0], [0, 30]]) expect(finder.map((_, i) => text(y + i, x, 7))).toEqual(finder);
    // The format bits for level L and masks 0 to 7, as the standard lists them.
    const known = ["111011111000100", "111001011110011", "111110110101010", "111100010011101", "110011000101111", "110001100011000", "110110001000001", "110100101110110"];
    const column = [rows[8][0], rows[8][1], rows[8][2], rows[8][3], rows[8][4], rows[8][5], rows[8][7], rows[8][8], rows[7][8], rows[5][8], rows[4][8], rows[3][8], rows[2][8], rows[1][8], rows[0][8]];
    expect(known).toContain(column.map(Number).join(""));
    expect(rows[37 - 8][8]).toBe(true);
  });
  it("refuses what does not fit", () => {
    expect(() => qr("x".repeat(900))).toThrow();
  });
});
