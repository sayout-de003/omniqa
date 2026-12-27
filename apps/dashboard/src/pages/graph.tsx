import { type ReactNode, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router";
import { ep } from "../api/endpoints";
import { useGet, useList } from "../api/hooks";
import type { Feature, Graph, GraphNode } from "../api/types";
import { EvidenceView } from "../components/evidence";
import { AiTag, Button, Code, ConfidenceTag, Empty, Facts, Load, PageHeader, Panel, SelectField, Status, Table, TextField, Time } from "../components/ui";
import { around, layout, NODE } from "../lib/graph";
import { num, words } from "../lib/format";
import { useProjectId } from "./project";

const seen = (status: string) => status === "observed" || status === "verified";

export function GraphPage() {
  const id = useProjectId();
  const q = useGet<Graph>(ep.graph(id));
  return (
    <>
      <PageHeader title="Architecture" meta="How features, pages, endpoints, code and findings connect. Solid outline: seen running. Dashed: inferred from code or a specification." />
      <Load q={q}>{(g) => (g.nodes.length ? <Explorer graph={g} projectId={id} /> : <Panel><Empty title="No map yet">Run a discovery to build it.</Empty></Panel>)}</Load>
    </>
  );
}

function Explorer({ graph, projectId }: { graph: Graph; projectId: string }) {
  const [params, setParams] = useSearchParams();
  const features = useList<Feature>(ep.features(projectId), { limit: 200 });
  const [kinds, setKinds] = useState<string[]>([]);
  const [search, setSearch] = useState("");
  const [asList, setAsList] = useState(false);
  const wanted = features.items.find((f) => f.id === params.get("feature"));
  const selected = graph.nodes.find((n) => n.id === params.get("node")) ?? (wanted && graph.nodes.find((n) => n.kind === "feature" && n.key === wanted.key));
  const focus = params.get("focus") === "1" || (!!wanted && !params.has("node"));
  const select = (n: GraphNode | null, f = focus) => setParams(n ? { node: n.id, ...(f ? { focus: "1" } : {}) } : {}, { replace: true });
  const allKinds = [...new Set(graph.nodes.map((n) => n.kind))];

  const shown = useMemo(() => {
    let g = focus && selected ? around(graph, selected.id, 2) : graph;
    const s = search.trim().toLowerCase();
    if (kinds.length || s) {
      const keep = new Set(g.nodes.filter((n) => (!kinds.length || kinds.includes(n.kind)) && (!s || `${n.label} ${n.key}`.toLowerCase().includes(s))).map((n) => n.id));
      g = { nodes: g.nodes.filter((n) => keep.has(n.id)), edges: g.edges.filter((e) => keep.has(e.from_id) && keep.has(e.to_id)) };
    }
    return g;
  }, [graph, focus, selected, kinds, search]);

  return (
    <div className="grid gap-4 xl:grid-cols-[minmax(0,1fr)_22rem]">
      <Panel flush>
        <div className="flex flex-wrap items-end gap-3 border-b border-line p-4">
          <TextField className="w-56" label="Search the map" type="search" value={search} onChange={(e) => setSearch(e.target.value)} />
          <SelectField className="w-44" label="Show" value={kinds[0] ?? ""} onChange={(e) => setKinds(e.target.value ? [e.target.value] : [])}><option value="">Everything</option>{allKinds.map((k) => <option key={k} value={k}>{words(k)}</option>)}</SelectField>
          <Button aria-pressed={focus} disabled={!selected} onClick={() => select(selected ?? null, !focus)}>{focus ? "Show the whole map" : "Show only what is connected"}</Button>
          <Button aria-pressed={asList} onClick={() => setAsList(!asList)}>{asList ? "Show map" : "Show list"}</Button>
        </div>
        {graph.truncated && <p className="border-b border-line px-4 py-2 text-warn">This project is large, so only the first {num(graph.nodes.length)} items are loaded.</p>}
        {!shown.nodes.length ? <Empty title="Nothing matches" /> : asList ? (
          <Table label="Items on the map" rows={shown.nodes.slice(0, 500)} columns={[
            { head: "Item", wide: true, cell: (n) => <button className="text-left text-accent underline underline-offset-2" onClick={() => select(n)}>{n.label}</button> },
            { head: "Type", cell: (n) => words(n.kind) }, { head: "Status", cell: (n) => <Status value={n.status} /> }, { head: "Confidence", cell: (n) => <ConfidenceTag value={n.confidence} /> },
          ]} />
        ) : <Canvas graph={shown} selected={selected?.id} onSelect={select} />}
      </Panel>
      <Panel title={selected ? "Selected item" : "Details"} className="self-start">{selected ? <Details node={selected} graph={graph} onSelect={select} /> : <p className="text-muted">Select an item to see its evidence and what it connects to.</p>}</Panel>
    </div>
  );
}

function Canvas({ graph, selected, onSelect }: { graph: Graph; selected?: string; onSelect: (n: GraphNode) => void }) {
  const l = useMemo(() => layout(graph), [graph]);
  const [zoom, setZoom] = useState(1);
  const drag = useRef<{ x: number; y: number; left: number; top: number } | null>(null);
  const linked = new Set(selected ? l.edges.filter((e) => e.from_id === selected || e.to_id === selected).flatMap((e) => [e.from_id, e.to_id]) : []);
  return (
    <>
      <div className="flex flex-wrap items-center gap-1 px-4 py-2">
        <Button look="quiet" aria-label="Zoom out" onClick={() => setZoom(Math.max(0.4, zoom - 0.2))}>−</Button>
        <span className="w-12 text-center tabular-nums">{Math.round(zoom * 100)}%</span>
        <Button look="quiet" aria-label="Zoom in" onClick={() => setZoom(Math.min(2, zoom + 0.2))}>+</Button>
        <span className="ml-2 text-muted">{num(l.placed.size)} items, {num(l.edges.length)} links{l.hidden > 0 && `. ${num(l.hidden)} more are not drawn: search, filter or use the list.`}</span>
      </div>
      <div className="max-h-[70dvh] min-h-64 cursor-grab overflow-auto border-t border-line bg-bg p-4 active:cursor-grabbing"
        onPointerDown={(e) => { if (e.pointerType === "mouse" && !(e.target as Element).closest("[role=button]")) { const b = e.currentTarget; drag.current = { x: e.clientX, y: e.clientY, left: b.scrollLeft, top: b.scrollTop }; b.setPointerCapture(e.pointerId); } }}
        onPointerMove={(e) => { const d = drag.current; if (d) { e.currentTarget.scrollLeft = d.left - (e.clientX - d.x); e.currentTarget.scrollTop = d.top - (e.clientY - d.y); } }}
        onPointerUp={() => { drag.current = null; }}>
        <svg width={(l.width + 4) * zoom} height={(l.height + 4) * zoom} viewBox={`-2 -2 ${l.width + 4} ${l.height + 4}`} role="group" aria-label="Architecture map. Use Tab to move between items.">
          {l.kinds.map((k, i) => <text key={k} x={i * (NODE.w + NODE.gapX)} y={12} fontSize={12} fontWeight={600} fill="var(--muted)">{words(k)}</text>)}
          <g fill="none">{l.edges.map((e) => {
            const a = l.placed.get(e.from_id)!, b = l.placed.get(e.to_id)!;
            const right = b.x >= a.x, on = e.from_id === selected || e.to_id === selected;
            const x1 = a.x + (right ? NODE.w : 0), x2 = b.x + (right && a.x !== b.x ? 0 : NODE.w), y1 = a.y + NODE.h / 2, y2 = b.y + NODE.h / 2;
            const bend = a.x === b.x ? 30 : (x2 - x1) / 2;
            return <path key={e.id} d={`M${x1} ${y1}C${x1 + bend} ${y1} ${a.x === b.x ? x2 + 30 : x2 - bend} ${y2} ${x2} ${y2}`} stroke={on ? "var(--accent)" : "var(--control)"} strokeOpacity={on ? 1 : selected ? 0.2 : 0.45} strokeWidth={on ? 2 : 1} strokeDasharray={seen(e.status) ? undefined : "4 3"} />;
          })}</g>
          {[...l.placed.values()].map(({ node: n, x, y }) => (
            <g key={n.id} role="button" tabIndex={0} aria-pressed={n.id === selected} aria-label={`${words(n.kind)}: ${n.label}. ${words(n.status)}.`} transform={`translate(${x} ${y})`}
              opacity={selected && n.id !== selected && !linked.has(n.id) ? 0.55 : 1} onClick={() => onSelect(n)} onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); onSelect(n); } }}>
              <title>{n.label}</title>
              <rect width={NODE.w} height={NODE.h} rx={6} fill={n.id === selected ? "var(--tint)" : "var(--panel)"} stroke={n.id === selected ? "var(--accent)" : n.kind === "finding" ? "var(--bad)" : "var(--control)"} strokeWidth={n.id === selected ? 2 : 1} strokeDasharray={seen(n.status) ? undefined : "4 3"} />
              <text x={10} y={NODE.h / 2 + 4} fontSize={12} fill="var(--ink)">{n.label.length > 25 ? `${n.label.slice(0, 24)}…` : n.label}</text>
            </g>
          ))}
        </svg>
      </div>
    </>
  );
}

function Details({ node, graph, onSelect }: { node: GraphNode; graph: Graph; onSelect: (n: GraphNode) => void }) {
  const byId = useMemo(() => new Map(graph.nodes.map((n) => [n.id, n])), [graph]);
  const links = graph.edges.filter((e) => e.from_id === node.id || e.to_id === node.id);
  const at = node.data.ref as { path?: string; line_start?: number } | undefined;
  const path = at?.path ?? (typeof node.data.path === "string" ? node.data.path : undefined);
  return (
    <div className="grid gap-4">
      <h3 className="font-semibold wrap-anywhere">{node.label}</h3>
      {node.origin === "llm" && <div><AiTag /></div>}
      <Facts items={[
        ["Type", words(node.kind)], ["Status", <Status value={node.status} />], ["Confidence", <ConfidenceTag value={node.confidence} />],
        ["Found in", node.origin === "llm" ? "AI" : words(node.origin)], ["Last seen", <Time value={node.last_observed_at} />],
        ...(path ? [["Source", <Code>{path}{at?.line_start ? `:${at.line_start}` : ""}</Code>] as [string, ReactNode]] : []),
        ...(node.commit_sha ? [["Commit", <Code>{node.commit_sha.slice(0, 10)}</Code>] as [string, ReactNode]] : []),
      ]} />
      {node.evidence_id && <details><summary className="cursor-pointer font-medium">Evidence</summary><div className="mt-2"><EvidenceView id={node.evidence_id} /></div></details>}
      <div>
        <h4 className="mb-1 font-medium">Connected to {num(links.length)}</h4>
        <ul className="grid max-h-80 gap-1 overflow-y-auto">{links.slice(0, 200).map((e) => {
          const other = byId.get(e.from_id === node.id ? e.to_id : e.from_id);
          return other && <li key={e.id}><span className="text-muted">{words(e.kind)}: </span><button className="text-left text-accent underline underline-offset-2 wrap-anywhere" onClick={() => onSelect(other)}>{other.label}</button></li>;
        })}</ul>
      </div>
    </div>
  );
}
