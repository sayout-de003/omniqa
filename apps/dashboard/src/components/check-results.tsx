import { useState } from "react";
import { ep } from "../api/endpoints";
import { useGet } from "../api/hooks";
import type { CheckResult, LoadSeries } from "../api/types";
import { num, plural, words } from "../lib/format";
import { EvidenceView } from "./evidence";
import { Button, Dialog, Empty, Facts, Load, Panel, Status, Table } from "./ui";

const NAMES: Record<string, string> = { database: "Database check", load: "Load test", rules: "Code rules", dependencies: "Vulnerable packages" };
const strings = (v: unknown) => (Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : []);
const ms = (v: number | null | undefined) => (v == null ? "–" : `${num(Math.round(v))} ms`);
const percent = (v: number) => `${num(Number((v * 100).toFixed(2)))}%`;

/** What each check of a run measured. A check that did not run says why, and is never shown as passed. */
export function CheckResults({ runId, live }: { runId: string; live: boolean }) {
  const q = useGet<CheckResult[]>(ep.runChecks(runId), undefined, { every: live ? 5_000 : false });
  const [open, setOpen] = useState<string | null>(null);
  return (
    <Panel title="Checks" flush>
      <Load q={q}>{(all) => all.length ? <ul className="divide-y divide-line">{all.map((c) => (
        <li key={c.check} className="grid gap-3 p-4">
          <div className="flex flex-wrap items-center justify-between gap-2"><h3 className="font-medium">{NAMES[c.check] ?? words(c.check)}</h3><Status value={c.status} label={{ completed: "Finished", partial: "Partly finished", skipped: "Did not run" }[c.status]} /></div>
          {c.reason && <p>{c.reason}</p>}
          {(c.status === "completed" || c.status === "partial") && <><p>{c.findings ? `${plural(c.findings, "finding")}. See the Findings tab.` : c.status === "completed" ? "No problems found." : "No problems found in the part that finished."}</p>{c.check === "load" ? <LoadMetrics m={c.metrics} /> : <Metrics m={c.metrics} />}</>}
          {c.evidence_ids.length > 0 && <div className="flex flex-wrap gap-2">{c.evidence_ids.map((id, i) => <Button key={id} onClick={() => setOpen(id)}>{c.evidence_ids.length > 1 ? `Open report ${i + 1}` : "Open report"}</Button>)}</div>}
        </li>))}</ul> : <Empty title="No checks yet" />}</Load>
      <Dialog title="Report" open={open !== null} onClose={() => setOpen(null)}>{open && <EvidenceView id={open} />}</Dialog>
    </Panel>
  );
}

const Notes = ({ title, list }: { title?: string; list: string[] }) => !list.length ? null : <div>{title && <p className="font-medium">{title}</p>}<ul className="list-disc pl-5 text-muted">{list.map((n, i) => <li key={i} className="wrap-anywhere">{n}</li>)}</ul></div>;
function Metrics({ m }: { m: Record<string, unknown> }) {
  const facts = Object.entries(m).filter(([, v]) => typeof v === "number" || typeof v === "string").map(([k, v]): [string, string] => [words(k), typeof v === "number" ? num(v) : String(v)]);
  return <><Facts items={facts} /><Notes title="Not finished" list={strings(m.not_finished)} /><Notes list={strings(m.notes)} /></>;
}

type LoadReport = { profile: string; users: number; seconds: number; total: LoadSeries; stages: Record<string, LoadSeries>; requests: Record<string, LoadSeries>; thresholds: { metric: string; limit: number; actual: number | null; passed: boolean | null; note: string }[]; judged_on: string; notes: string[] };
const limitText: Record<string, (v: number) => string> = { p95_ms: (v) => `95% within ${num(v)} ms`, error_rate: (v) => `At most ${percent(v)} failed`, min_rps: (v) => `At least ${num(v)} requests per second` };
const actualText: Record<string, (v: number) => string> = { p95_ms: (v) => ms(v), error_rate: percent, min_rps: (v) => `${num(v)} per second` };
function LoadMetrics({ m }: { m: Record<string, unknown> }) {
  const r = m as Partial<LoadReport>;
  if (!r.total) return null;
  const rows = [{ id: "Whole test", s: r.total }, ...Object.entries(r.stages ?? {}).map(([k, s]) => ({ id: `Stage: ${words(k)}`, s })), ...Object.entries(r.requests ?? {}).map(([k, s]) => ({ id: k, s }))];
  return (
    <>
      <p>{words(r.profile)}: up to {num(r.users)} users for {num(r.seconds)} seconds.</p>
      {!!r.thresholds?.length && <ul className="grid gap-1">{r.thresholds.map((t) => <li key={t.metric}><Status value={t.passed === null ? "blocked" : t.passed ? "passed" : "failed"} label={limitText[t.metric]?.(t.limit) ?? words(t.metric)} /><span className="text-muted">: {t.actual === null ? "not measured" : `measured ${actualText[t.metric]?.(t.actual) ?? num(t.actual)}`}{t.passed === null && `, could not be judged. ${t.note}`}</span></li>)}</ul>}
      <Table label="Load test measurements" rows={rows} columns={[
        { head: "Part", wide: true, cell: (x) => x.id }, { head: "Requests", right: true, cell: (x) => num(x.s.requests) }, { head: "Failed", right: true, cell: (x) => (x.s.requests ? percent(x.s.error_rate) : "–") }, { head: "Per second", right: true, cell: (x) => num(x.s.requests_per_second) },
        { head: "Half within", right: true, cell: (x) => ms(x.s.p50_ms) }, { head: "95% within", right: true, cell: (x) => ms(x.s.p95_ms) }, { head: "99% within", right: true, cell: (x) => ms(x.s.p99_ms) },
      ]} />
      <Notes list={strings(r.notes)} />
    </>
  );
}
