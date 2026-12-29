import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { useParams, useSearchParams } from "react-router";
import { stream } from "../api/client";
import { ep } from "../api/endpoints";
import { refresh, useAction, useCan, useGet, useList } from "../api/hooks";
import type { Evidence, Execution, Finding, Run, RunEvent } from "../api/types";
import { EvidenceList, EvidenceView } from "../components/evidence";
import { CheckResults } from "../components/check-results";
import { AskClaude } from "../components/ask-claude";
import { LiveView } from "../components/live-view";
import { StartRun } from "../components/start-run";
import { AiTag, Button, ButtonLink, Code, Confirm, ConfidenceTag, Dialog, Empty, EvidenceLevelTag, Facts, ListTable, Load, More, PageHeader, Panel, SelectField, SeverityTag, Stat, Stats, Status, Table, Tag, TextLink, Time } from "../components/ui";
import { duration, num, words } from "../lib/format";
import { useProjectId } from "./project";
import { Pictures } from "./visual";

export const isOver = (status: string) => ["completed", "partial", "failed", "cancelled"].includes(status);
const statuses = ["queued", "analyzing", "discovering", "planning", "running", "investigating", "completed", "partial", "failed", "cancelled"];

export function Runs() {
  const id = useProjectId();
  const [params, setParams] = useSearchParams();
  const status = params.get("status") ?? "";
  const q = useList<Run>(ep.runs(id), { status }, { every: 10_000 });
  return (
    <>
      <PageHeader title="Test runs" actions={<><ButtonLink to={`/projects/${id}/visual`}>Visual baselines</ButtonLink><StartRun projectId={id} /></>} />
      <Panel flush>
        <div className="border-b border-line p-4"><SelectField className="max-w-56" label="Status" value={status} onChange={(e) => setParams(e.target.value ? { status: e.target.value } : {})}><option value="">All</option>{statuses.map((s) => <option key={s} value={s}>{words(s)}</option>)}</SelectField></div>
        <ListTable q={q} label="Test runs" empty={<Empty title="No runs">{status ? "No run has this status." : "Start one to explore and test the application."}</Empty>} columns={[
          { head: "Run", cell: (r) => <><TextLink to={r.id}>{words(r.kind)}</TextLink><br /><span className="text-muted"><Time value={r.created_at} /></span></> },
          { head: "Status", cell: (r) => <Status value={r.status} label={r.needs_approval ? "Waiting for approval" : undefined} /> },
          { head: "Started by", cell: (r) => words(r.trigger) },
          { head: "Branch", cell: (r) => <>{r.branch ? <Code>{r.branch}</Code> : "–"}{r.pull_request && ` #${r.pull_request}`}</> },
          { head: "Passed", right: true, cell: (r) => num(r.summary.executions?.passed) }, { head: "Failed", right: true, cell: (r) => num(r.summary.executions?.failed) }, { head: "Blocked", right: true, cell: (r) => num(r.summary.executions?.blocked) },
          { head: "Quality gate", cell: (r) => <GateStatus run={r} /> }, { head: "Time", cell: (r) => duration(r.started_at, r.finished_at) },
        ]} />
      </Panel>
    </>
  );
}
const GateStatus = ({ run }: { run: Run }) => run.gate.passed == null ? <>–</> : <Status value={run.gate.passed ? "passed" : "failed"} />;

const MAX_EVENTS = 2000;
/** Follows a run's timeline, and refreshes its counts while it changes. */
export function useRunEvents(runId: string) {
  const [events, setEvents] = useState<RunEvent[]>([]);
  const [state, setState] = useState<"connecting" | "live" | "reconnecting" | "ended" | "failed">("connecting");
  const client = useQueryClient();
  useEffect(() => {
    const stop = new AbortController();
    let queue: RunEvent[] = [];
    let changed = false;
    setEvents([]);
    // Batched, so a burst of events causes one render.
    const flush = () => {
      if (!queue.length) return;
      const batch = queue;
      queue = [];
      setEvents((old) => [...old, ...batch].slice(-MAX_EVENTS));
      changed = true;
    };
    const fast = setInterval(flush, 250);
    const slow = setInterval(() => { if (changed) { changed = false; void refresh(client); } }, 4000);
    stream(ep.runEvents(runId), { message: (m) => { try { queue.push(JSON.parse(m.data)); } catch { /* skip a malformed event */ } }, state: setState }, stop.signal)
      .then(() => { if (!stop.signal.aborted) { flush(); setState("ended"); void refresh(client); } }, () => setState("failed"));
    return () => { stop.abort(); clearInterval(fast); clearInterval(slow); };
  }, [runId, client]);
  return { events, state };
}

export function RunDetail() {
  const projectId = useProjectId();
  const { runId } = useParams();
  const q = useGet<Run>(ep.run(runId!), undefined, { every: 15_000 });
  return <Load q={q}>{(r) => <RunView run={r} projectId={projectId} />}</Load>;
}

type RunTab = "results" | "findings" | "pictures" | "evidence";
const tabs: RunTab[] = ["results", "findings", "pictures", "evidence"];
const browserNames: Record<string, string> = { firefox: "Firefox", webkit: "WebKit (Safari)" };
/** The same scenarios in other browsers. Each count is what that browser gave. */
const BrowserComparison = ({ counts }: { counts: NonNullable<Run["summary"]["compatibility"]> }) => (
  <Panel title="Other browsers" flush><Table label="Other browsers" rows={Object.entries(counts).map(([id, c]) => ({ id, ...c }))} columns={[
    { head: "Browser", cell: (b) => browserNames[b.id] ?? words(b.id) }, { head: "Passed", right: true, cell: (b) => num(b.passed) }, { head: "Failed", right: true, cell: (b) => num(b.failed) }, { head: "Not evaluated", right: true, cell: (b) => num(b.not_evaluated) },
  ]} /><p className="border-t border-line p-4 text-muted">Problems that only one browser has are under Findings.</p></Panel>
);

function RunView({ run, projectId }: { run: Run; projectId: string }) {
  const can = useCan();
  const live = useRunEvents(run.id);
  const act = useAction();
  const go = (a: "pause" | "resume" | "cancel" | "approve") => act.mutate({ path: ep.runAction(run.id, a) });
  const over = isOver(run.status);
  const s = run.summary.executions;
  const [tab, setTab] = useState<RunTab>(run.kind === "checks" ? "findings" : "results");
  const paused = run.pause_requested || run.status === "paused";
  return (
    <>
      <PageHeader title={`${words(run.kind)} run`} back={{ to: `/projects/${projectId}/runs`, label: "Test runs" }}
        meta={<><Status value={run.status} label={run.needs_approval ? "Waiting for approval" : undefined} /><span>Started <Time value={run.started_at} /></span><span>{duration(run.started_at, run.finished_at)}</span>{run.commit_sha && <span>Commit <Code>{run.commit_sha.slice(0, 10)}</Code></span>}</>}
        actions={<><AskClaude question={`Use OmniQA. Look at test run ${run.id} of project ${projectId}, and tell me what works, what is broken and why.`} />{over && can("reports:read") && <ButtonLink to={`/projects/${projectId}/reports/${run.id}`}>Open report</ButtonLink>}{!over && can("runs:execute") && <>
          {!run.needs_approval && <Button busy={act.isPending} disabled={run.cancel_requested} onClick={() => go(paused ? "resume" : "pause")}>{paused ? "Resume" : "Pause"}</Button>}
          <Button look="danger" busy={act.isPending} disabled={run.cancel_requested} onClick={() => go("cancel")}>{run.cancel_requested ? "Stopping…" : "Stop run"}</Button></>}</>} />
      {run.needs_approval && <div className="mb-4 flex flex-wrap items-center justify-between gap-3 rounded-lg border border-warn bg-panel p-4"><div><strong>This run needs approval.</strong>{Array.isArray(run.config.approval_reasons) ? <ul className="list-disc pl-5">{run.config.approval_reasons.map((x) => <li key={String(x)}>{String(x)}</li>)}</ul> : " It targets production or may change data."}</div>
        {can("runs:approve_sensitive") && <Confirm look="primary" label="Approve run" title="Approve this run?" confirm="Approve run" text="It starts right away in the chosen environment. Your name is recorded." onConfirm={() => go("approve")} />}</div>}
      {run.status_detail && <p className="mb-4">{run.status_detail}</p>}
      {run.status === "partial" && <p className="mb-4 rounded-lg border border-warn p-3">Part of this run could not be completed, so its results do not cover everything that was planned.</p>}
      {!!run.summary.problems?.length && <ul className="mb-4 list-disc pl-5">{run.summary.problems.map((x) => <li key={x}>{x}</li>)}</ul>}
      {run.kind !== "checks" && <Stats>
        <Stat label="Passed" value={num(s?.passed)} /><Stat label="Failed" value={num(s?.failed)} note="A failed check. See findings for actual defects." />
        <Stat label="Blocked" value={num(s?.blocked)} note="Could not be checked. Not a pass." /><Stat label="Flaky" value={num(s?.flaky)} note="Failed once, then passed." />
      </Stats>}
      <div className="grid gap-4 xl:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]">
        <div className="grid content-start gap-4">
          {!over && !run.needs_approval && run.status !== "queued" && <LiveView runId={run.id} />}
          {run.gate.passed != null && <Panel title="Quality gate"><p className="mb-2"><GateStatus run={run} /></p><ul className="grid gap-1">{run.gate.rules?.map((r, i) => <li key={i}><Status value={r.passed ? "passed" : "failed"} label={r.description} />{!r.passed && r.detail && <span className="text-muted">: {r.detail}</span>}</li>)}</ul></Panel>}
          {!!run.summary.checks && <CheckResults runId={run.id} live={!over} />}
          {!!run.summary.compatibility && <BrowserComparison counts={run.summary.compatibility} />}
          <Panel flush>
            <div role="tablist" aria-label="Run details" className="flex gap-1 overflow-x-auto border-b border-line px-2">{tabs.map((t, i, all) => (
              <button key={t} role="tab" id={`tab-${t}`} aria-selected={tab === t} aria-controls="run-panel" tabIndex={tab === t ? 0 : -1} onClick={() => setTab(t)}
                onKeyDown={(e) => { const d = e.key === "ArrowRight" ? 1 : e.key === "ArrowLeft" ? -1 : 0; if (d) { const n = all[(i + d + all.length) % all.length]; setTab(n); document.getElementById(`tab-${n}`)?.focus(); } }}
                className={`-mb-px border-b-2 px-3 py-2.5 -outline-offset-2 ${tab === t ? "border-accent font-medium" : "border-transparent text-muted"}`}>{words(t)}</button>))}</div>
            <div role="tabpanel" id="run-panel" aria-labelledby={`tab-${tab}`}>{tab === "results" ? <Results run={run} projectId={projectId} /> : tab === "evidence" ? <RunEvidence run={run} /> : tab === "pictures" ? <Pictures run={run} /> : <RunFindings run={run} projectId={projectId} />}</div>
          </Panel>
        </div>
        <Timeline {...live} />
      </div>
    </>
  );
}

const purpose = (p: string) => {
  const [kind, browser] = p.split(":");
  if (browser) return `In ${browserNames[browser] ?? words(browser)}`;
  return kind === "reproduce" ? "Repeat of a failure" : "Fix check";
};
function Results({ run, projectId }: { run: Run; projectId: string }) {
  const [open, setOpen] = useState<Execution | null>(null);
  const q = useList<Execution>(ep.runResults(run.id));
  return (
    <>
      <ListTable q={q} label="Scenario results" empty={<Empty title={isOver(run.status) ? "No scenario was executed" : "No results yet"} />} columns={[
        { head: "Scenario", wide: true, cell: (e) => <><button className="text-left text-accent underline underline-offset-2" onClick={() => setOpen(e)}>{e.scenario_title}</button><p className="flex gap-1">{e.purpose !== "test" && <Tag>{purpose(e.purpose)}</Tag>}{e.quarantined && <Tag>Quarantined</Tag>}</p></> },
        { head: "Result", cell: (e) => <><Status value={e.status} />{e.flaky && <><br /><Tag>Flaky</Tag></>}</> },
        { head: "Cause", cell: (e) => words(e.failure_classification) }, { head: "Time", cell: (e) => duration(e.started_at, e.finished_at) },
      ]} />
      <Dialog title={open?.scenario_title ?? ""} open={open !== null} onClose={() => setOpen(null)}>{open && <ExecutionView item={open} projectId={projectId} />}</Dialog>
    </>
  );
}
export function ExecutionView({ item, projectId }: { item: Execution; projectId: string }) {
  const r = item.result;
  return (
    <div className="grid gap-4">
      <div className="flex flex-wrap items-center gap-4"><Status value={item.status} />{item.failure_classification && <span>Cause: {words(item.failure_classification)}</span>}<TextLink to={`/projects/${projectId}/scenarios/${item.scenario_id}`}>Open scenario</TextLink></div>
      {!r ? <p className="text-muted">No result has been reported yet.</p> : <>
        {r.summary && <p>{r.summary}</p>}
        <ol className="grid gap-3">{r.steps.map((s) => (
          <li key={s.index} className="border-l-2 border-line pl-3">
            <p className="flex flex-wrap justify-between gap-2"><span>{s.index + 1}. {s.title}</span><Status value={s.status} /></p>
            {s.error && <p className="text-bad wrap-anywhere">{s.error}</p>}
            {r.assertions.filter((a) => a.step_index === s.index).map((a, i) => (
              <div key={i} className="mt-1 text-xs"><Status value={a.passed === null ? "blocked" : a.passed ? "passed" : "failed"} label={a.assertion.description || words(a.assertion.kind)} />
                {a.passed === false && <div className="mt-1 pl-4"><Facts items={[["Expected", a.expected], ["Actual", a.actual], ["Basis", <EvidenceLevelTag value={a.evidence_level} />]]} /></div>}</div>))}
            {s.screenshot_evidence_id && <details className="mt-1"><summary className="cursor-pointer text-accent">Screenshot</summary><div className="mt-2"><EvidenceView id={s.screenshot_evidence_id} /></div></details>}
          </li>))}</ol>
        {r.console_errors.length > 0 && <details><summary className="cursor-pointer font-medium">Browser errors ({num(r.console_errors.length)})</summary><ul className="mt-1 grid gap-1">{r.console_errors.map((c, i) => <li key={i}><Code>{c}</Code></li>)}</ul></details>}
        <p className="text-xs text-muted">{Object.entries(r.environment).map(([k, v]) => `${words(k)}: ${v}`).join(" · ")}</p>
      </>}
    </div>
  );
}
function RunEvidence({ run }: { run: Run }) {
  const q = useList<Evidence>(ep.runEvidence(run.id));
  return <Load q={{ ...q, data: q.isSuccess ? q.items : undefined }}>{(e) => (e.length ? <><EvidenceList items={e} /><More q={q} /></> : <Empty title="No evidence captured yet" />)}</Load>;
}
function RunFindings({ run, projectId }: { run: Run; projectId: string }) {
  const q = useList<Finding>(ep.findings(projectId), { run_id: run.id });
  return <ListTable q={q} label="Findings in this run" empty={<Empty title="No findings in this run">{!isOver(run.status) && "Failures are repeated and checked before they become findings."}</Empty>} columns={[
    { head: "Finding", wide: true, cell: (f) => <TextLink to={`/projects/${projectId}/findings/${f.id}`}>{f.title}</TextLink> },
    { head: "Severity", cell: (f) => <SeverityTag value={f.severity} /> }, { head: "Confidence", cell: (f) => <ConfidenceTag value={f.confidence} /> },
  ]} />;
}

const connection = { connecting: "Connecting…", live: "Live", reconnecting: "Reconnecting…", ended: "Finished", failed: "Live updates are unavailable. Reload to try again." };
export function Timeline({ events, state }: ReturnType<typeof useRunEvents>) {
  const box = useRef<HTMLDivElement>(null);
  const [follow, setFollow] = useState(true);
  useEffect(() => { if (follow && box.current) box.current.scrollTop = box.current.scrollHeight; }, [events, follow]);
  const shot = events.findLast((e) => typeof e.data.evidence_id === "string" && (e.data.type === "screenshot" || e.type.includes("screenshot")));
  return (
    <div className="grid content-start gap-4">
      {shot && state === "live" && <Panel title="Latest screenshot"><EvidenceView id={String(shot.data.evidence_id)} /></Panel>}
      <Panel title="Timeline" flush actions={<span role="status" className="text-muted">{connection[state]}</span>}>
        <div ref={box} tabIndex={0} role="log" aria-live="off" aria-label="Run timeline" className="max-h-[60dvh] overflow-y-auto" onScroll={(e) => { const b = e.currentTarget; setFollow(b.scrollHeight - b.scrollTop - b.clientHeight < 40); }}>
          {!events.length ? <p className="p-4 text-muted">{state === "ended" ? "No events were recorded." : "Waiting for the first event…"}</p> : (
            <ol className="divide-y divide-line">{events.map((e) => (
              <li key={e.id} className="grid grid-cols-[4.5rem_minmax(0,1fr)] gap-x-3 px-4 py-1.5">
                <time dateTime={e.at} className="font-mono text-xs leading-5 text-muted">{new Date(e.at).toLocaleTimeString([], { hour12: false })}</time>
                <span className="wrap-anywhere">{e.type.startsWith("step.planned") && <span className="text-muted">Next: </span>}{e.message}{e.data.ai === true && <> <AiTag /></>}</span>
              </li>))}</ol>)}
        </div>
        {!follow && <div className="border-t border-line p-2 text-center"><Button look="quiet" onClick={() => setFollow(true)}>Jump to the latest</Button></div>}
      </Panel>
    </div>
  );
}
