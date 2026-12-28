import { useState } from "react";
import { useParams } from "react-router";
import { ep } from "../api/endpoints";
import { useAction, useCan, useGet, useList } from "../api/hooks";
import type { Finding, OriginalFailure, Repair, SuiteOutcome } from "../api/types";
import { DiffView } from "../components/diff";
import { AiTag, Button, Code, Check, ConfidenceTag, Confirm, Dialog, Empty, Facts, FormError, ListTable, Load, PageHeader, Panel, Pre, SeverityTag, Status, TextArea, TextLink, Time } from "../components/ui";
import { num } from "../lib/format";
import { outside } from "../lib/leave";
import { useProjectId } from "./project";

export function Repairs() {
  const id = useProjectId();
  const q = useList<Repair>(ep.repairs(id), undefined, { every: 10_000 });
  return (
    <>
      <PageHeader title="Repairs" meta="Proposed fixes. Nothing reaches your code until a person approves it." />
      <Panel flush><ListTable q={q} label="Repairs" empty={<Empty title="No repair proposals">Open a finding that is linked to code and choose “Propose a fix”.</Empty>} columns={[
        { head: "Proposal", wide: true, cell: (r) => <TextLink to={r.id}>{r.strategy ? r.strategy.split("\n")[0].slice(0, 140) : "Repair proposal"}</TextLink> },
        { head: "Status", cell: (r) => <Status value={r.status} /> }, { head: "Confidence", cell: (r) => <ConfidenceTag value={r.confidence} /> },
        { head: "Warnings", right: true, cell: (r) => num(r.warnings.length) }, { head: "Created", cell: (r) => <Time value={r.created_at} /> },
      ]} /></Panel>
    </>
  );
}

export function RepairDetail() {
  const { repairId } = useParams();
  const q = useGet<Repair>(ep.repair(repairId!), undefined, { every: 5_000 });
  return <Load q={q}>{(r) => <View r={r} />}</Load>;
}

const verdicts: Record<OriginalFailure, [string, string]> = {
  fixed: ["passed", "Repeated, and gone with this change"], still_fails: ["failed", "Repeated, and it still fails with this change"], broken: ["failed", "This change breaks the scenario"], not_shown: ["partial", "Did not appear in the sandbox, so this proves nothing"], not_repeated: ["partial", "Not repeated"],
};
const suite = (s: SuiteOutcome | undefined) => (s ? `${num(s.passed)} passed, ${num(s.failed)} failed` : "Not run");

function View({ r }: { r: Repair }) {
  const base = `/projects/${useProjectId()}`;
  const can = useCan();
  const finding = useGet<Finding>(ep.finding(r.finding_id));
  const act = useAction();
  const [approving, setApproving] = useState(false);
  const approve = useAction({ quiet: true, done: "Fix approved", onSuccess: () => setApproving(false) });
  const serious = r.warnings.some((w) => w.blocking);
  const go = (a: "approve" | "reject" | "verify" | "create-pull-request" | "suggest-test" | "add-suggested-test") => act.mutate({ path: ep.repairAction(r.id, a), body: {} });
  const last = r.verifications?.[0];
  const decided = ["approved", "rejected", "pr_open", "merged"].includes(r.status);
  const verified = r.status === "verified";
  const pull = outside(r.pull_request_url);
  const verdict = last?.result.original_failure;
  const open = can("repairs:propose") && !decided && r.status !== "verifying";
  const test = r.suggested_test;
  return (
    <>
      <PageHeader title="Repair proposal" back={{ to: `${base}/repairs`, label: "Repairs" }} meta={<><Status value={r.status} />{r.author === "llm" && <AiTag />}<span className="inline-flex gap-1.5">Confidence: <ConfidenceTag value={r.confidence} /></span></>}
        actions={<>
          {can("repairs:propose") && !decided && r.patch && r.status !== "verifying" && <Button busy={act.isPending} onClick={() => go("verify")}>{last ? "Run tests again" : "Run tests"}</Button>}
          {can("repairs:approve") && !decided && <><Button look="primary" disabled={!verified} onClick={() => { approve.reset(); setApproving(true); }}>Approve</Button><Confirm label="Reject" title="Reject this fix?" text="The proposal is kept for reference but cannot be used." confirm="Reject fix" onConfirm={() => go("reject")} /></>}
          {can("repairs:approve") && r.status === "approved" && <Confirm look="primary" busy={act.isPending} label="Open pull request" title="Open a pull request?" confirm="Open pull request" text="OmniQA pushes a new branch to your repository and opens a pull request. It never merges it." onConfirm={() => go("create-pull-request")} />}</>} />
      {!decided && !verified && can("repairs:approve") && <p className="mb-4 text-muted">You can approve this after its tests have passed.</p>}
      {r.warnings.length > 0 && <div role="note" className="mb-4 rounded-lg border border-warn bg-panel p-4"><h2 className="font-semibold text-warn">Check this before you approve</h2><ul className="list-disc pl-5">{r.warnings.map((w, i) => <li key={i}><strong>{w.blocking && "Serious: "}</strong>{w.message} <Code>{w.path}</Code></li>)}</ul></div>}
      <div className="grid gap-4 xl:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]">
        <Panel title="Changes" flush><DiffView patch={r.patch} /></Panel>
        <div className="grid content-start gap-4">
          <Panel title="Original failure"><Load q={finding}>{(f) => <div className="grid gap-2"><TextLink to={`${base}/findings/${f.id}`}>{f.title}</TextLink><div className="flex gap-4"><SeverityTag value={f.severity} /><ConfidenceTag value={f.confidence} /></div>{f.root_cause.text && <p>{f.root_cause.text}</p>}</div>}</Load></Panel>
          <Panel title="Approach"><p className="mb-3 max-w-prose whitespace-pre-line">{r.strategy || "Not written yet."}</p><Facts items={[["Based on commit", <Code>{r.base_commit.slice(0, 10)}</Code>], ["Branch", r.branch ? <Code>{r.branch}</Code> : "Not created"],
            ["Pull request", pull ? <a className="text-accent underline underline-offset-2" href={pull} target="_blank" rel="noreferrer">Open the pull request</a> : "Not opened"]]} /></Panel>
          <Panel title="Test results">{!last ? <p className="text-muted">The tests have not been run with this change.</p> : <div className="grid gap-3">
            <Status value={last.ok === null ? "running" : last.ok ? "passed" : "failed"} />{last.result.error && <p className="text-bad wrap-anywhere">{last.result.error}</p>}
            {last.result.reason && <p>{last.result.reason}</p>}
            {verdict && <div><h3 className="font-medium">Original failure</h3><Status value={verdicts[verdict][0]} label={verdicts[verdict][1]} />{verdict === "not_repeated" && <p className="text-muted">OmniQA can repeat it when it knows how your application starts: <TextLink to={`${base}/connect`}>Connections</TextLink>, “How it starts”.</p>}</div>}
            <Facts items={[["Before the change", suite(last.result.baseline)], ["After the change", suite(last.result.patched)], ["Isolated with", last.result.sandbox || "–"], ["Run", <Time value={last.created_at} />]]} />
            <Names title="Tests this breaks" list={last.result.new_failures} /><Names title="Tests this fixes" list={last.result.fixed} /></div>}</Panel>
          {(test || (open && r.patch)) && <Panel title="Suggested test" actions={open && !test?.added && <Button busy={act.isPending} onClick={() => go("suggest-test")}>{test ? "Suggest another" : "Suggest a test"}</Button>}>{test ? <div className="grid gap-3">
            <div className="flex flex-wrap gap-3"><AiTag />{test.added && <Status value="completed" label="Part of the change" />}</div><p>{test.explanation}</p><Code>{test.path}</Code><Pre label={`Suggested test ${test.path}`}>{test.content}</Pre>
            {open && !test.added && <Confirm look="plain" label="Add to the change" title="Add this test to the change?" text="The change is a different one then, so its tests have to run again before anyone can approve it." confirm="Add test" onConfirm={() => go("add-suggested-test")} />}</div> : <p className="text-muted">AI can write a test that fails without the fix. It is only added when you say so.</p>}</Panel>}
        </div>
      </div>
      <Dialog title="Approve this fix?" open={approving} onClose={() => setApproving(false)}>
        <form className="grid gap-4" onSubmit={(e) => { e.preventDefault(); const f = new FormData(e.currentTarget); approve.mutate({ path: ep.repairAction(r.id, "approve"), body: serious ? { acknowledge_warnings: f.has("ack"), reason: f.get("reason") } : {} }); }}>
          <p>Your approval is recorded. Afterwards you can open a pull request.</p>
          {serious && <><Check name="ack" required label="I read the serious warnings and still want this change" /><TextArea label="Why is that acceptable?" name="reason" required minLength={3} maxLength={2000} /></>}
          <FormError error={approve.error} /><Button type="submit" look="primary" busy={approve.isPending}>Approve fix</Button>
        </form>
      </Dialog>
    </>
  );
}
const Names = ({ title, list }: { title: string; list?: string[] }) => !list?.length ? null : <div><h3 className="font-medium">{title} ({num(list.length)})</h3><ul className="max-h-48 overflow-y-auto">{list.map((x) => <li key={x}><Code>{x}</Code></li>)}</ul></div>;
