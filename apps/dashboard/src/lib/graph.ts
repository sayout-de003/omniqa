import type { Graph, GraphNode } from "../api/types";

/** Column order, from what users see to what stores the data. Unknown kinds go last. */
export const KINDS = ["role", "feature", "page", "form", "component", "endpoint", "handler", "symbol", "model", "scenario", "test", "finding"];
export const NODE = { w: 176, h: 34, gapX: 56, gapY: 10, top: 28 };
const PER_COLUMN = 60;

export type Placed = { node: GraphNode; x: number; y: number };

/** Nodes at most `depth` edges from `start`. */
export function around(g: Graph, start: string, depth: number): Graph {
  const next = new Map<string, string[]>();
  for (const e of g.edges) {
    next.set(e.from_id, [...(next.get(e.from_id) ?? []), e.to_id]);
    next.set(e.to_id, [...(next.get(e.to_id) ?? []), e.from_id]);
  }
  const seen = new Set([start]);
  let edge = [start];
  for (let i = 0; i < depth; i++) {
    edge = edge.flatMap((id) => next.get(id) ?? []).filter((id) => !seen.has(id) && seen.add(id));
  }
  return { nodes: g.nodes.filter((n) => seen.has(n.id)), edges: g.edges.filter((e) => seen.has(e.from_id) && seen.has(e.to_id)) };
}

/** One column for each kind. Rows are ordered by the average row of their neighbours, which limits crossings. */
export function layout(g: Graph) {
  const kinds = [...KINDS, ...new Set(g.nodes.map((n) => n.kind).filter((k) => !KINDS.includes(k)))].filter((k) => g.nodes.some((n) => n.kind === k));
  const columns = kinds.map((k) => g.nodes.filter((n) => n.kind === k).sort((a, b) => a.label.localeCompare(b.label)));
  const near = new Map<string, string[]>();
  for (const e of g.edges) {
    near.set(e.from_id, [...(near.get(e.from_id) ?? []), e.to_id]);
    near.set(e.to_id, [...(near.get(e.to_id) ?? []), e.from_id]);
  }
  const row = new Map<string, number>();
  const index = () => columns.forEach((c) => c.forEach((n, i) => row.set(n.id, i)));
  index();
  for (let pass = 0; pass < 4; pass++) {
    for (const c of columns) {
      const weight = new Map(c.map((n) => {
        const r = (near.get(n.id) ?? []).map((id) => row.get(id)).filter((x) => x !== undefined);
        return [n.id, r.length ? r.reduce((a, b) => a + b, 0) / r.length : row.get(n.id)!];
      }));
      c.sort((a, b) => weight.get(a.id)! - weight.get(b.id)!);
    }
    index();
  }
  const placed = new Map<string, Placed>();
  let hidden = 0;
  columns.forEach((c, x) => {
    hidden += Math.max(0, c.length - PER_COLUMN);
    c.slice(0, PER_COLUMN).forEach((node, y) => placed.set(node.id, { node, x: x * (NODE.w + NODE.gapX), y: NODE.top + y * (NODE.h + NODE.gapY) }));
  });
  return {
    placed, hidden, kinds,
    edges: g.edges.filter((e) => placed.has(e.from_id) && placed.has(e.to_id)),
    width: Math.max(1, kinds.length) * (NODE.w + NODE.gapX) - NODE.gapX,
    height: NODE.top + Math.max(1, ...columns.map((c) => Math.min(c.length, PER_COLUMN))) * (NODE.h + NODE.gapY),
  };
}
