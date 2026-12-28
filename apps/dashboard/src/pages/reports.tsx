import { useState } from "react";
import { useParams } from "react-router";
import { ep } from "../api/endpoints";
import { download, useGet, useList } from "../api/hooks";
import type { Environment, Ratio, Report, RunReport, TrendPoint } from "../api/types";
import { Outcomes } from "../components/outcomes";
import { useToast } from "../components/toast";
import { Button, ButtonLink, Code, ConfidenceTag, Empty, ListTable, Load, PageHeader, Panel, SelectField, SeverityTag, Stat, Stats, Status, Table, Tag, TextField, TextLink, Time } from "../components/ui";
import { duration, num, words } from "../lib/format";
import { useProjectId } from "./project";

export function Reports() {
  const id = useProjectId();
  const [f, setF] = useState({ environment_id: "", branch: "" });
  const envs = useList<Environment>(ep.environments(id));
  const trends = useGet<TrendPoint[]>(ep.trends(id), f);
  const reports = useList<Report>(ep.reports(id));
  return (
    <>
      <PageHeader title="Reports" actions={<ButtonLink look="primary" to={`/projects/${id}/reports/period`}>Report for a period</ButtonLink>} />
      <div className="grid gap-4">
        <Panel title="Scenario outcomes by run" flush>
          <div className="grid gap-3 border-b border-line p-4 sm:grid-cols-3">
            <SelectField label="Environment" value={f.environment_id} onChange={(e) => setF({ ...f, environment_id: e.target.value })}><option value="">All</option>{envs.items.map((e) => <option key={e.id} value={e.id}>{e.name}</option>)}</SelectField>
            <TextField label="Branch" value={f.branch} placeholder="All" onChange={(e) => setF({ ...f, branch: e.target.value })} />
          </div>
          <Load q={trends}>{(t) => <Outcomes runs={t} base={`/projects/${id}`} />}</Load>
        </Panel>
        <Panel title="Run reports" flush><ListTable q={{ ...reports, items: reports.items.filter((r) => r.run_id) }} label="Run reports" empty={<Empty title="No reports yet">Every finished run gets one.</Empty>} columns={[
          { head: "Report", wide: true, cell: (r) => <TextLink to={r.run_id!}>{words(r.kind)} report</TextLink> }, { head: "Created", cell: (r) => <Time value={r.created_at} /> },
        ]} /></Panel>
      </div>
    </>
  );
}

const FORMATS = [["html", "HTML", "html"], ["csv", "CSV", "csv"], ["pdf", "PDF", "pdf"], ["json", "JSON", "json"], ["junit", "JUnit", "xml"], ["sarif", "SARIF", "sarif"]] as const;

export function ReportDetail() {
  const { runId } = useParams();
  const id = useProjectId();
  const base = `/projects/${id}`;
  const toast = useToast();
  const q = useGet<RunReport>(ep.runReport(runId!), { format: "json" });
  const save = (format: string, extension: string) => void download(ep.runReport(runId!), `omniqa-${runId}.${extension}`, { format, download: true }).catch((e: Error) => toast(e.message, "bad"));
  return (
    <>
      <PageHeader title="Run report" back={{ to: `${base}/reports`, label: "Reports" }} actions={FORMATS.map(([k, l, x]) => <Button key={k} onClick={() => save(k, x)}>Download {l}</Button>)}
        meta={q.data && <><Status value={q.data.run.status} /><span>{q.data.run.environment}</span>{q.data.run.commit_sha && <Code>{q.data.run.commit_sha.slice(0, 10)}</Code>}<span><Time value={q.data.run.finished_at} /></span><span>{duration(q.data.run.started_at, q.data.run.finished_at)}</span><TextLink to={`${base}/runs/${runId}`}>Open run</TextLink></>} />
      <Load q={q}>{(r) => <Body r={r} base={base} />}</Load>
    </>
  );
}
function Body({ r, base }: { r: RunReport; base: string }) {
  const n = r.summary.executions, c = r.summary.coverage;
  const coverage: { id: string; v: Ratio }[] = c ? [{ id: "Features exercised", v: c.features }, { id: "Scenarios evaluated", v: c.scenarios }, { id: "Selected scenarios that finished", v: c.execution }, { id: "Backend routes requested", v: c.source }] : [];
  const titles = new Map(r.executions.map((e) => [e.scenario_id, e.title]));
  return (
    <div className="grid gap-4">
      {n && <div className="-mb-4"><Stats><Stat label="Passed" value={num(n.passed)} /><Stat label="Failed" value={num(n.failed)} /><Stat label="Flaky" value={num(n.flaky)} note="Neither passed nor failed." /><Stat label="Not evaluated" value={num(n.not_evaluated)} note="Blocked or cancelled." /></Stats></div>}
      {!!r.summary.problems?.length && <Panel title="Problems during the run"><ul className="list-disc pl-5">{r.summary.problems.map((p) => <li key={p}>{p}</li>)}</ul></Panel>}
      {r.gate.passed != null && <Panel title="Quality gate"><Status value={r.gate.passed ? "passed" : "failed"} /><ul className="mt-2 grid gap-1">{r.gate.rules?.map((g) => <li key={g.key}><Status value={g.passed ? "passed" : "failed"} label={g.description} />{!g.passed && g.detail && <span className="text-muted">: {g.detail}</span>}</li>)}</ul></Panel>}
      <Panel title="Findings" flush>{r.findings.length ? <Table label="Findings" rows={r.findings} columns={[{ head: "Finding", wide: true, cell: (f) => <TextLink to={`${base}/findings/${f.id}`}>{f.title}</TextLink> }, { head: "Severity", cell: (f) => <SeverityTag value={f.severity} /> }, { head: "Confidence", cell: (f) => <ConfidenceTag value={f.confidence} /> }, { head: "Type", cell: (f) => words(f.classification) }]} /> : <Empty title="No findings in this run" />}</Panel>
      {r.regression && <Panel title="Compared with the previous run"><div className="grid gap-4 sm:grid-cols-3">{([["Now failing", r.regression.newly_failing], ["Now passing", r.regression.newly_passing], ["Still failing", r.regression.still_failing]] as const).map(([l, ids]) => <div key={l}><h3 className="font-medium">{l} ({num(ids.length)})</h3><ul>{ids.map((i) => <li key={i}><TextLink to={`${base}/scenarios/${i}`}>{titles.get(i) ?? i}</TextLink></li>)}</ul></div>)}</div></Panel>}
      <div className="grid gap-4 xl:grid-cols-2">
        <Panel title="Coverage" flush><Table label="Coverage" rows={coverage} columns={[{ head: "Measure", cell: (x) => x.id }, { head: "Covered", right: true, cell: ({ v }) => (v.total ? `${num(v.covered)} of ${num(v.total)}` : v.note ?? "None found") }, { head: "Percent", right: true, cell: ({ v }) => (v.percent == null ? "–" : `${v.percent}%`) }]} /><p className="border-t border-line p-4 text-muted">{r.limits}</p></Panel>
        <Panel title="Features not tested" flush>{r.untested_features.length ? <Table label="Features not tested" rows={r.untested_features} columns={[{ head: "Feature", wide: true, cell: (f) => f.name }, { head: "Status", cell: (f) => <Status value={f.status} /> }]} /> : <Empty title="Every known feature was tested" />}</Panel>
      </div>
      <Panel title="Scenarios" flush>{r.executions.length ? <Table label="Scenarios" rows={r.executions} columns={[{ head: "Scenario", wide: true, cell: (e) => <><TextLink to={`${base}/scenarios/${e.scenario_id}`}>{e.title}</TextLink>{e.quarantined && <> <Tag>Quarantined</Tag></>}{e.summary && <p className="text-muted">{e.summary}</p>}</> }, { head: "Result", cell: (e) => <Status value={e.flaky ? "flaky_test" : e.status} label={e.flaky ? "Flaky" : undefined} /> }, { head: "Category", cell: (e) => words(e.category) }, { head: "Seconds", right: true, cell: (e) => (e.duration_seconds == null ? "–" : e.duration_seconds.toFixed(1)) }]} /> : <Empty title="No scenario was executed" />}</Panel>
    </div>
  );
}
