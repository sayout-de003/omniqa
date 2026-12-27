import { useState } from "react";
import { useNavigate } from "react-router";
import type { TrendPoint } from "../api/types";
import { dateTime, num } from "../lib/format";
import { Button, Table, TextLink } from "./ui";

const series = [
  { key: "passed", label: "Passed", icon: "✓", fill: "var(--mark-good)" },
  { key: "failed", label: "Failed", icon: "✕", fill: "var(--mark-bad)" },
  { key: "flaky", label: "Flaky", icon: "~", fill: "var(--mark-none)" },
  { key: "blocked", label: "Blocked", icon: "!", fill: "var(--mark-warn)" },
] as const;
const H = 120, W = 24, GAP = 12;

/** Scenario outcomes of recent finished runs, oldest first, as the API returns them. */
export function Outcomes({ runs, base }: { runs: TrendPoint[]; base: string }) {
  const [table, setTable] = useState(false);
  const [active, setActive] = useState<string | null>(null);
  const navigate = useNavigate();
  const rows = runs.filter((r) => r.executions.total !== undefined).slice(-20).map((r) => ({ ...r, id: r.run_id }));
  if (!rows.length) return <p className="p-4 text-muted">No finished run has reported results yet.</p>;
  const total = (r: TrendPoint) => series.reduce((n, s) => n + (r.executions[s.key] ?? 0), 0);
  const top = Math.max(1, ...rows.map(total));
  const shown = rows.find((r) => r.id === active);
  const describe = (r: TrendPoint) => `${dateTime(r.finished_at)}: ${series.map((s) => `${num(r.executions[s.key] ?? 0)} ${s.label.toLowerCase()}`).join(", ")}`;
  return (
    <div className="p-4">
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <ul className="flex flex-wrap gap-4">{series.map((s) => <li key={s.key} className="flex items-center gap-1.5"><span aria-hidden="true" className="size-2.5 rounded-xs" style={{ background: s.fill }} />{s.icon} {s.label}</li>)}</ul>
        <Button look="quiet" onClick={() => setTable(!table)}>{table ? "Show chart" : "Show table"}</Button>
      </div>
      {table ? (
        <Table label="Scenario outcomes by run" rows={rows} columns={[
          { head: "Run", cell: (r) => <TextLink to={`${base}/runs/${r.id}`}>{dateTime(r.finished_at)}</TextLink> },
          ...series.map((s) => ({ head: s.label, right: true, cell: (r: TrendPoint) => num(r.executions[s.key] ?? 0) })),
        ]} />
      ) : (
        <>
          <div className="overflow-x-auto">
            <svg width={rows.length * (W + GAP) + 36} height={H + 8} role="group" aria-label="Scenario outcomes by run, oldest first">
              <line x1={30} x2="100%" y1={4} y2={4} stroke="var(--line)" /><line x1={30} x2="100%" y1={H + 4} y2={H + 4} stroke="var(--line)" />
              <text x={24} y={10} textAnchor="end" fontSize={11} fill="var(--muted)">{num(top)}</text><text x={24} y={H + 6} textAnchor="end" fontSize={11} fill="var(--muted)">0</text>
              {rows.map((r, i) => {
                let y = H + 4;
                const x = 36 + i * (W + GAP);
                return (
                  <g key={r.id} role="link" tabIndex={0} aria-label={describe(r)} className="cursor-pointer" onMouseEnter={() => setActive(r.id)} onFocus={() => setActive(r.id)}
                    onClick={() => navigate(`${base}/runs/${r.id}`)} onKeyDown={(e) => { if (e.key === "Enter") navigate(`${base}/runs/${r.id}`); }}>
                    <rect x={x - GAP / 2} y={4} width={W + GAP} height={H} fill={active === r.id ? "var(--raised)" : "transparent"} />
                    {series.map((s) => {
                      const h = ((r.executions[s.key] ?? 0) / top) * H;
                      if (!h) return null;
                      y -= h;
                      return <rect key={s.key} x={x} y={y} width={W} height={Math.max(1, h - 2)} rx={2} fill={s.fill} />;
                    })}
                  </g>
                );
              })}
            </svg>
          </div>
          <p className="mt-2 min-h-5 text-muted">{shown ? describe(shown) : "Point at a run to see its counts."}</p>
        </>
      )}
    </div>
  );
}
