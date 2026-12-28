import { useState } from "react";
import { useSearchParams } from "react-router";
import { ep } from "../api/endpoints";
import { useCan, useGet, useList, useSession } from "../api/hooks";
import type { Environment, ReportDocument, WeekSummary, Workspace } from "../api/types";
import { DocumentView, Downloads } from "../components/report-document";
import { CATEGORIES } from "../components/scenario-editor";
import { Empty, Load, PageHeader, Panel, SelectField, Table, TextField, TextLink } from "../components/ui";
import { num, words } from "../lib/format";
import { period } from "../lib/report";
import { useProjectId } from "./project";

const kinds: Record<string, string> = {
  release: "Release readiness", execution: "Test runs", features: "Features", defects: "Defects", security: "Security", performance: "Performance", visual: "Visual changes", accessibility: "Accessibility", repairs: "Repairs",
};
function useFilters() {
  const [params, setParams] = useSearchParams();
  const get = (k: string) => params.get(k) ?? "";
  const set = (k: string, v: string) => { const p = new URLSearchParams(params); if (v) p.set(k, v); else p.delete(k); setParams(p, { replace: true }); };
  return { get, set, field: (k: string) => ({ value: get(k), onChange: (e: { target: { value: string } }) => set(k, e.target.value) }) };
}

export function PeriodReport() {
  const id = useProjectId();
  const f = useFilters();
  const kind = f.get("kind") in kinds ? f.get("kind") : "release";
  const envs = useList<Environment>(ep.environments(id));
  const path = ep.projectReport(id, kind);
  const params = { ...period(f.get("from"), f.get("to")), environment_id: f.get("environment"), branch: f.get("branch"), commit_sha: f.get("commit"), application_version: f.get("version"), category: f.get("category"), severity: f.get("severity") };
  const q = useGet<ReportDocument>(path, { ...params, format: "json" });
  return (
    <>
      <PageHeader title="Report for a period" back={{ to: `/projects/${id}/reports`, label: "Reports" }} actions={<Downloads path={path} name={kind} params={params} />} />
      <Panel className="mb-4"><div className="grid gap-3 sm:grid-cols-3">
        <SelectField label="Report" value={kind} onChange={(e) => f.set("kind", e.target.value)}>{Object.entries(kinds).map(([k, l]) => <option key={k} value={k}>{l}</option>)}</SelectField>
        <TextField label="From" type="date" {...f.field("from")} hint="Empty: 90 days before the end." /><TextField label="To" type="date" {...f.field("to")} hint="Empty: now. Days are in UTC." />
        <SelectField label="Environment" {...f.field("environment")}><option value="">All</option>{envs.items.map((e) => <option key={e.id} value={e.id}>{e.name}</option>)}</SelectField>
        <SelectField label="Category" {...f.field("category")}><option value="">All</option>{CATEGORIES.map((c) => <option key={c} value={c}>{words(c)}</option>)}</SelectField>
        <SelectField label="Severity" {...f.field("severity")}><option value="">All</option>{["critical", "high", "medium", "low", "info"].map((c) => <option key={c} value={c}>{words(c)}</option>)}</SelectField>
        <TextField label="Branch" placeholder="All" {...f.field("branch")} /><TextField label="Commit" placeholder="All" hint="The full commit id." {...f.field("commit")} /><TextField label="Application version" placeholder="All" {...f.field("version")} />
      </div></Panel>
      <Load q={q}>{(d) => <DocumentView d={d} />}</Load>
    </>
  );
}

/** All projects of the organization side by side. */
export function Quality() {
  const { org } = useSession();
  const can = useCan()("reports:read");
  const f = useFilters();
  const ws = useList<Workspace>(ep.workspaces);
  const path = ep.orgReport(org.id);
  const params = { ...period(f.get("from"), f.get("to")), workspace_id: f.get("workspace") };
  const q = useGet<ReportDocument>(can ? path : null, { ...params, format: "json" });
  if (!can) return <><PageHeader title="Quality" /><Panel><Empty title="You don’t have access to reports" /></Panel></>;
  return (
    <>
      <PageHeader title="Quality" meta="All projects side by side." actions={<Downloads path={path} name="quality" params={params} />} />
      <div className="grid gap-4">
        <Week />
        <Panel><div className="grid gap-3 sm:grid-cols-3">
          <TextField label="From" type="date" {...f.field("from")} hint="Empty: 90 days before the end." /><TextField label="To" type="date" {...f.field("to")} hint="Empty: now. Days are in UTC." />
          {ws.items.length > 1 && <SelectField label="Workspace" {...f.field("workspace")}><option value="">All</option>{ws.items.map((w) => <option key={w.id} value={w.id}>{w.name}</option>)}</SelectField>}</div></Panel>
        <Load q={q}>{(d) => <DocumentView d={d} />}</Load>
      </div>
    </>
  );
}

const share = (v: number | null) => (v === null ? "No results" : `${num(v)}%`);
function Week() {
  const [day, setDay] = useState("");
  const q = useGet<WeekSummary>(ep.weekly, { day });
  return (
    <Panel title="Weekly summary" flush>
      <div className="border-b border-line p-4"><TextField className="max-w-56" label="A day of the week" type="date" value={day} onChange={(e) => setDay(e.target.value)} hint="Empty: last week." /></div>
      <Load q={q}>{(w) => <>
        <p className="px-4 pt-4 text-muted">Week {w.week}, from {new Date(w.from).toLocaleDateString(undefined, { timeZone: "UTC", dateStyle: "medium" })}. Everything here is counted from finished runs and stored findings.</p>
        {!w.projects.length ? <Empty title="No projects" /> : <Table label="Weekly summary" rows={w.projects} columns={[
          { head: "Project", wide: true, cell: (p) => <TextLink to={`/projects/${p.id}`}>{p.name}</TextLink> }, { head: "Runs", right: true, cell: (p) => num(p.runs) },
          { head: "Tests passed", right: true, cell: (p) => <>{share(p.pass_percent)}{p.pass_percent !== null && <span className="block text-xs text-muted">{num(p.tests_passed)} of {num(p.tests_evaluated)}</span>}</> }, { head: "Week before", right: true, cell: (p) => share(p.previous_pass_percent) },
          { head: "Quality gate", cell: (p) => (p.gate_passed + p.gate_failed ? `${num(p.gate_passed)} passed, ${num(p.gate_failed)} failed` : "–") }, { head: "Newly failing", right: true, cell: (p) => num(p.scenarios_newly_failing) },
          { head: "New findings", right: true, cell: (p) => num(p.new_findings) }, { head: "Verified fixed", right: true, cell: (p) => num(p.verified_fixed) }, { head: "Repairs merged", right: true, cell: (p) => num(p.repairs_merged) },
          { head: "Open now", cell: (p) => Object.entries(p.open_findings).filter(([, n]) => n).map(([k, n]) => `${num(n)} ${k}`).join(", ") || "None" },
        ]} />}</>}</Load>
    </Panel>
  );
}
