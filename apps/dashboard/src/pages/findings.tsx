import { type ReactNode, useState } from "react";
import { useNavigate, useParams, useSearchParams } from "react-router";
import { ep } from "../api/endpoints";
import { useAction, useCan, useGet, useList, useSession } from "../api/hooks";
import type { Finding, FindingReview, Member, Repair, SourceRef } from "../api/types";
import { AskClaude } from "../components/ask-claude";
import { EvidenceList } from "../components/evidence";
import { Issues } from "../components/issues";
import { AiTag, Button, Code, ConfidenceTag, Dialog, Empty, EvidenceLevelTag, Facts, FormError, ListTable, Load, PageHeader, Panel, Pre, SelectField, SeverityTag, Status, TextArea, TextField, TextLink, Time } from "../components/ui";
import { num, words } from "../lib/format";
import { useProjectId } from "./project";

const CLASSES = ["confirmed_bug", "potential_bug", "regression", "security_vulnerability", "performance_degradation", "visual_defect", "accessibility_defect", "infrastructure_failure", "environment_failure", "flaky_test", "configuration_issue", "unverified"];
const STATUSES = ["open", "triaged", "fixed", "verified_fixed", "dismissed"];
const LEVELS = ["critical", "high", "medium", "low", "info"];

const leanings: Record<FindingReview["leaning"], string> = { defect: "Claude checked it: a real bug", not_a_defect: "Claude checked it: probably not a bug", unclear: "Claude checked it: not clear" };

export function Findings() {
  const id = useProjectId();
  const [params, setParams] = useSearchParams();
  const f = { q: params.get("q") ?? "", status: params.get("status") ?? "open", severity: params.get("severity") ?? "", confidence: params.get("confidence") ?? "", classification: params.get("classification") ?? "" };
  const set = (k: string, v: string) => { const p = new URLSearchParams(params); p.set(k, v); setParams(p, { replace: true }); };
  const q = useList<Finding>(ep.findings(id), { ...f, status: f.status === "all" ? "" : f.status });
  const pick = (k: keyof typeof f, label: string, options: string[]) => <SelectField label={label} value={f[k]} onChange={(e) => set(k, e.target.value)}><option value={k === "status" ? "all" : ""}>All</option>{options.map((o) => <option key={o} value={o}>{words(o)}</option>)}</SelectField>;
  return (
    <>
      <PageHeader title="Findings" meta="Severity is the possible impact. Confidence is how strong the evidence is." />
      <Panel flush>
        <div className="grid gap-3 border-b border-line p-4 sm:grid-cols-3 xl:grid-cols-5">
          <TextField label="Search" type="search" value={f.q} onChange={(e) => set("q", e.target.value)} />{pick("status", "Status", STATUSES)}{pick("severity", "Severity", LEVELS)}{pick("confidence", "Confidence", ["high", "medium", "low"])}{pick("classification", "Type", CLASSES)}
        </div>
        <ListTable q={q} label="Findings" empty={<Empty title="No findings">Nothing matches these filters. Findings only cover what has been tested.</Empty>} columns={[
          { head: "Finding", wide: true, cell: (x) => <><TextLink to={x.id}>{x.title}</TextLink>{x.agent_leaning && x.agent_leaning !== "defect" && <p className="text-muted">{leanings[x.agent_leaning as FindingReview["leaning"]]}</p>}</> }, { head: "Severity", cell: (x) => <SeverityTag value={x.severity} /> }, { head: "Confidence", cell: (x) => <ConfidenceTag value={x.confidence} /> },
          { head: "Type", cell: (x) => <Status value={x.classification} /> }, { head: "Status", cell: (x) => <Status value={x.status} /> }, { head: "First seen", cell: (x) => <Time value={x.created_at} /> },
        ]} />
      </Panel>
    </>
  );
}

export function FindingDetail() {
  const { findingId } = useParams();
  const q = useGet<Finding>(ep.finding(findingId!));
  return <Load q={q}>{(f) => <View f={f} />}</Load>;
}

const stepText = (s: unknown): ReactNode => (typeof s === "string" ? s : s && typeof s === "object" && "title" in s ? String(s.title) : <Code>{JSON.stringify(s)}</Code>);

function View({ f }: { f: Finding }) {
  const projectId = useProjectId();
  const base = `/projects/${projectId}`;
  const can = useCan();
  const navigate = useNavigate();
  const { org } = useSession();
  const [dismissing, setDismissing] = useState(false);
  const act = useAction();
  const dismiss = useAction({ quiet: true, done: "Finding dismissed", onSuccess: () => setDismissing(false) });
  const propose = useAction<Repair>({ onSuccess: (r) => navigate(`${base}/repairs/${r.id}`) });
  const verify = useAction<{ run_id: string }>({ onSuccess: (r) => navigate(`${base}/runs/${r.run_id}`) });
  const members = useList<Member>(can("findings:write") ? ep.members(org.id) : null, { limit: 200 });
  const write = can("findings:write") && (f.classification !== "security_vulnerability" || can("security:manage")), closed = f.status === "dismissed" || f.status === "verified_fixed";
  const patch = (body: Partial<Finding> & { assignee_id?: string | null }) => act.mutate({ method: "PATCH", path: ep.finding(f.id), body });
  const cause = f.root_cause;
  return (
    <>
      <PageHeader title={f.title} back={{ to: `${base}/findings`, label: "Findings" }}
        meta={<><SeverityTag value={f.severity} /><span className="inline-flex gap-1.5">Confidence: <ConfidenceTag value={f.confidence} /></span><Status value={f.classification} /><Status value={f.status} /></>}
        actions={<>
          {!closed && <AskClaude question={`Use OmniQA. Call testing_guide with role checker and follow it for finding ${f.id} of project ${projectId}.`} />}
          {can("runs:execute") && f.status !== "dismissed" && f.scenario_id && <Button busy={verify.isPending} onClick={() => verify.mutate({ path: ep.findingAction(f.id, "verify") })}>Test again</Button>}
          {can("repairs:propose") && !closed && f.source_refs.length > 0 && <Button look="primary" busy={propose.isPending} onClick={() => propose.mutate({ path: ep.propose(f.id), body: {} })}>Propose a fix</Button>}
          {write && !closed && <Button onClick={() => setDismissing(true)}>Dismiss</Button>}
          {write && f.status === "dismissed" && <Button onClick={() => patch({ status: "open" })}>Reopen</Button>}</>} />
      <div className="grid gap-4 xl:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]">
        <div className="grid content-start gap-4">
          <Panel title="What happened"><div className="grid gap-4">
            {f.description && <p className="max-w-prose whitespace-pre-line">{f.description}</p>}
            <div className="grid gap-4 sm:grid-cols-2"><div><h3 className="font-medium">Expected</h3><p className="wrap-anywhere whitespace-pre-line">{f.expected || "Not recorded"}</p></div><div><h3 className="font-medium">Actual</h3><p className="wrap-anywhere whitespace-pre-line">{f.actual || "Not recorded"}</p></div></div>
          </div></Panel>
          <Panel title="How to reproduce">
            {f.reproduction.length ? <ol className="grid list-decimal gap-1 pl-5">{f.reproduction.map((s, i) => <li key={i}>{stepText(s)}</li>)}</ol> : <p className="text-muted">No steps were recorded.</p>}
            <p className="mt-3 text-muted">{f.attempted_count ? `Reproduced in ${num(f.reproduced_count)} of ${num(f.attempted_count)} attempts.` : "OmniQA has not tried to reproduce this yet."}</p>
          </Panel>
          {!!f.verification?.reviews?.length && <Panel title="Second look by Claude"><ul className="grid gap-4">{f.verification.reviews.map((r, i) => <li key={i}><Review r={r} old={r.run_id !== f.last_run_id} /></li>)}</ul></Panel>}
          <Panel title="Evidence" flush>{f.evidence?.length ? <EvidenceList items={f.evidence} /> : <Empty title="No evidence attached" />}</Panel>
          <Panel title="Likely cause" actions={write && <Button look="quiet" busy={act.isPending} onClick={() => act.mutate({ path: ep.findingAction(f.id, "investigate") })}>Investigate again</Button>}>
            {cause.text ? <div className="grid gap-3"><div className="flex flex-wrap gap-4">{cause.evidence_level && <EvidenceLevelTag value={cause.evidence_level} />}{cause.confidence && <span className="inline-flex gap-1.5">Confidence: <ConfidenceTag value={cause.confidence} /></span>}</div>
              <p className="max-w-prose whitespace-pre-line">{cause.text}</p>{!!cause.basis?.length && <div><h3 className="font-medium">Based on</h3><ul className="list-disc pl-5">{cause.basis.map((b, i) => <li key={i}>{typeof b === "string" ? b : JSON.stringify(b)}</li>)}</ul></div>}</div>
              : <p className="text-muted">No cause has been established.</p>}
            {cause.hypothesis && <section className="mt-4 grid gap-2 border-t border-line pt-4"><h3 className="font-medium">Possible explanation</h3>
              <div className="flex flex-wrap gap-4"><AiTag /><span className="inline-flex gap-1.5">Confidence: <ConfidenceTag value={cause.hypothesis.confidence} /></span></div>
              <p className="max-w-prose whitespace-pre-line">{cause.hypothesis.text}</p>
              {cause.hypothesis.suspects.length > 0 && <ul className="list-disc pl-5">{cause.hypothesis.suspects.map((s, i) => <li key={i}><Code>{s.path}:{s.line}</Code> {s.reason}</li>)}</ul>}</section>}
            {f.remediation && <div className="mt-4"><h3 className="font-medium">Suggested remedy</h3>{(cause.hypothesis || cause.evidence_level === "ai_interpretation") && <AiTag />}<p className="max-w-prose whitespace-pre-line">{f.remediation}</p></div>}
          </Panel>
          <Panel title="Related code">{f.source_refs.length ? <ul className="grid gap-4">{f.source_refs.map((r, i) => <li key={i}><Source r={r} /></li>)}</ul> : <p className="text-muted">No code is linked. Connect the source code to see where a failure comes from.</p>}</Panel>
        </div>
        <div className="grid content-start gap-4">
          <Panel title="Details"><Facts items={[
            ["Basis", <EvidenceLevelTag value={f.evidence_level} />], ["Page", f.page_url ? <Code>{f.page_url}</Code> : "–"], ["Version", f.application_version ?? "–"], ["Commit", f.commit_sha ? <Code>{f.commit_sha.slice(0, 10)}</Code> : "–"],
            ["First seen", <>{f.first_run_id ? <TextLink to={`${base}/runs/${f.first_run_id}`}><Time value={f.created_at} /></TextLink> : <Time value={f.created_at} />}</>],
            ["Last seen", f.last_run_id ? <TextLink to={`${base}/runs/${f.last_run_id}`}>Open run</TextLink> : "–"], ["Scenario", f.scenario_id ? <TextLink to={`${base}/scenarios/${f.scenario_id}`}>Open scenario</TextLink> : "–"],
            ...(f.repair_proposal_ids?.length ? [["Proposed fixes", <span className="grid">{f.repair_proposal_ids.map((x, i) => <TextLink key={x} to={`${base}/repairs/${x}`}>Proposal {i + 1}</TextLink>)}</span>] as [string, ReactNode]] : []),
            ...(f.dismiss_reason ? [["Dismissed because", f.dismiss_reason] as [string, string]] : []),
          ]} /></Panel>
          {write && <Panel title="Triage"><div className="grid gap-4">
            <SelectField label="Status" value={f.status} disabled={act.isPending || f.status === "dismissed"} onChange={(e) => patch({ status: e.target.value })}>{STATUSES.filter((s) => (s !== "dismissed" && s !== "verified_fixed") || s === f.status).map((s) => <option key={s} value={s}>{words(s)}</option>)}</SelectField>
            <SelectField label="Severity" value={f.severity} disabled={act.isPending} onChange={(e) => patch({ severity: e.target.value as Finding["severity"] })}>{LEVELS.map((s) => <option key={s} value={s}>{words(s)}</option>)}</SelectField>
            <SelectField label="Assigned to" value={f.assignee_id ?? ""} disabled={act.isPending} onChange={(e) => patch({ assignee_id: e.target.value || null })}><option value="">Nobody</option>{members.items.map((m) => <option key={m.user_id} value={m.user_id}>{m.name || m.email}</option>)}</SelectField>
            <p className="text-xs text-muted">“Verified fixed” is only set after OmniQA tests it again.</p></div></Panel>}
          <Issues findingId={f.id} write={write} />
        </div>
      </div>
      <Dialog title="Dismiss this finding" open={dismissing} onClose={() => setDismissing(false)}>
        <form className="grid gap-4" onSubmit={(e) => { e.preventDefault(); dismiss.mutate({ path: ep.findingAction(f.id, "dismiss"), body: { reason: new FormData(e.currentTarget).get("reason") } }); }}>
          <TextArea label="Why is this not a problem?" name="reason" required maxLength={2000} hint="It is saved with the finding." /><FormError error={dismiss.error} /><Button type="submit" look="primary" busy={dismiss.isPending}>Dismiss finding</Button>
        </form>
      </Dialog>
    </>
  );
}
const Review = ({ r, old }: { r: FindingReview; old: boolean }) => (
  <div className="grid gap-2"><p className="flex flex-wrap gap-3 font-medium">{leanings[r.leaning]} <span className="inline-flex gap-1.5 font-normal">Confidence: <ConfidenceTag value={r.confidence} /></span><AiTag /></p>
    <p className="text-muted"><Time value={r.at} />{old && ". This bug was tested again since then."}</p>
    <p className="max-w-prose whitespace-pre-line">{r.reason}</p>{r.cause && <p className="max-w-prose whitespace-pre-line">Cause: {r.cause}</p>}
    <p>What it tried:</p><ul className="list-disc pl-5">{r.tried.map((t, i) => <li key={i}>{t}</li>)}</ul>{r.source_refs.map((x, i) => <Source key={i} r={x} />)}</div>
);
const Source = ({ r }: { r: SourceRef }) => (
  <div className="grid gap-1"><Code>{r.path}{r.line_start ? `:${r.line_start}` : ""}{r.symbol ? ` ${r.symbol}` : ""}</Code>
    <p className="flex flex-wrap gap-3 text-muted">{r.reason}{r.confidence && <span className="inline-flex gap-1.5 text-ink">Confidence: <ConfidenceTag value={r.confidence} /></span>}</p>{r.excerpt && <Pre label={`Code from ${r.path}`}>{r.excerpt}</Pre>}</div>
);
