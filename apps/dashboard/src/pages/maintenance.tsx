import { type ReactNode, useState } from "react";
import { useSearchParams } from "react-router";
import { ep } from "../api/endpoints";
import { useAction, useCan, useGet, useList } from "../api/hooks";
import type { OwnedScenario, Suggestion, Target } from "../api/types";
import { TargetFields } from "../components/scenario-editor";
import { Button, Code, Confirm, Dialog, Empty, Facts, FormError, ListTable, Load, PageHeader, Panel, SelectField, Status, TextArea, TextLink, Time } from "../components/ui";
import { num, plural, words } from "../lib/format";
import { describeTarget } from "../lib/scenario";
import { useProjectId } from "./project";

/** Steps that no longer find their element, and who looks after each scenario. */
export function Maintenance() {
  const id = useProjectId();
  const can = useCan()("scenarios:approve");
  const [params, setParams] = useSearchParams();
  const status = params.get("status") ?? "pending";
  const q = useList<Suggestion>(ep.suggestions(id), { status: status === "all" ? "" : status });
  const [open, setOpen] = useState<Suggestion | null>(null);
  const act = useAction({ done: "Suggestion rejected" });
  return (
    <>
      <PageHeader title="Maintenance" back={{ to: `/projects/${id}/scenarios`, label: "Scenarios" }} meta="Steps that no longer find their element. A scenario only changes when a person approves it." />
      <div className="grid gap-4">
        <Panel title="Suggestions" flush>
          <div className="border-b border-line p-4"><SelectField className="max-w-56" label="Status" value={status} onChange={(e) => setParams({ status: e.target.value }, { replace: true })}>{["pending", "approved", "rejected", "outdated", "all"].map((s) => <option key={s} value={s}>{words(s)}</option>)}</SelectField></div>
          <ListTable q={q} label="Maintenance suggestions" empty={<Empty title="No suggestions">Every finished run looks for steps that could not find their element.</Empty>} columns={[
            { head: "Scenario", wide: true, cell: (s) => <><TextLink to={`/projects/${id}/scenarios/${s.scenario.id}`}>{s.scenario.title}</TextLink><p className="text-muted">Step {s.step_index + 1}{s.page_route && <>, on <Code>{s.page_route}</Code></>}</p></> },
            { head: "Now looks for", wide: true, cell: (s) => describeTarget(s.old_target) }, { head: "Suggested instead", wide: true, cell: (s) => (s.new_target ? describeTarget(s.new_target) : "Nothing similar enough") },
            { head: "Similarity", right: true, cell: (s) => (s.new_target ? `${num(Math.round(s.score * 100))}%` : "–") }, { head: "Runs blocked", right: true, cell: (s) => num(s.blocked_runs) }, { head: "Status", cell: (s) => <Status value={s.status} /> }, { head: "Found", cell: (s) => <Time value={s.created_at} /> },
            { head: "Actions", cell: (s) => can && s.status === "pending" && <div className="flex gap-1"><Button look="quiet" onClick={() => setOpen(s)}>Review</Button><Confirm look="quiet" label="Reject" title="Reject this suggestion?" text="The step stays as it is." confirm="Reject" onConfirm={() => act.mutate({ path: ep.suggestionAction(s.id, "reject"), body: {} })} /></div> },
          ]} />
        </Panel>
        <Ownership projectId={id} />
      </div>
      <Dialog title="Change this step?" open={open !== null} onClose={() => setOpen(null)}>{open && <Review s={open} projectId={id} done={() => setOpen(null)} />}</Dialog>
    </>
  );
}

const exact = (t: Target) => <Code>{Object.entries(t).filter(([k, v]) => v != null && v !== "" && k !== "description").map(([k, v]) => `${k}: ${v}`).join(", ") || "–"}</Code>;
function Review({ s, projectId, done }: { s: Suggestion; projectId: string; done: () => void }) {
  const [own, setOwn] = useState<Target | null>(s.new_target ? null : {});
  const a = useAction({ quiet: true, done: "The scenario has a new version", onSuccess: done });
  const empty = own !== null && !["role", "name", "label", "text", "test_id", "css"].some((k) => own[k as keyof Target]);
  return (
    <div className="grid gap-4">
      <Facts items={[["Scenario", s.scenario.title], ["Step", num(s.step_index + 1)], ["Now looks for", exact(s.old_target)], ["Suggested instead", s.new_target ? exact(s.new_target) : "Nothing similar enough"], ["Why", s.reason || "–"], ...(s.run_id ? [["Seen in", <TextLink to={`/projects/${projectId}/runs/${s.run_id}`}>Open the run</TextLink>] as [string, ReactNode]] : [])]} />
      <p>Check that it is the same control. If the control was removed by mistake, this is a defect and not a change to approve.</p>
      {own ? <TargetFields value={own} optional={false} onChange={(t) => setOwn(t ?? {})} /> : <div><Button onClick={() => setOwn({ ...s.new_target })}>Use another element</Button></div>}
      <FormError error={a.error} />
      <div><Button look="primary" busy={a.isPending} disabled={empty} onClick={() => a.mutate({ path: ep.suggestionAction(s.id, "approve"), body: { target: own } })}>Approve change</Button></div>
    </div>
  );
}

function Ownership({ projectId }: { projectId: string }) {
  const can = useCan()("scenarios:write");
  const rules = useGet<{ text: string; rules: number }>(ep.ownershipRules(projectId));
  const owned = useList<OwnedScenario>(ep.ownership(projectId));
  const save = useAction({ quiet: true, done: "Rules saved" });
  return (
    <div className="grid items-start gap-4 xl:grid-cols-2">
      <Panel title="Ownership rules"><Load q={rules}>{(r) => (
        <form className="grid gap-4" onSubmit={(e) => { e.preventDefault(); save.mutate({ method: "PUT", path: ep.ownershipRules(projectId), body: { text: new FormData(e.currentTarget).get("text") } }); }}>
          <p className="text-muted">These say who looks after a scenario. The last rule that matches decides.</p>
          <TextArea label="Rules" name="text" mono rows={10} maxLength={50_000} readOnly={!can} defaultValue={r.text} placeholder={"/shop/billing/   @payments\nfeature:auth.*   @identity\nroute:/admin/**  lead@example.com"} hint="One per line: a source path, feature:KEY or route:/PATH, and then the owners." />
          <FormError error={save.error} />{can && <div className="flex items-center gap-3"><Button type="submit" look="primary" busy={save.isPending}>Save rules</Button><span className="text-muted">{plural(r.rules, "rule")} stored</span></div>}
        </form>)}</Load></Panel>
      <Panel title="Who owns what" flush><ListTable q={owned} label="Owners of scenarios" empty={<Empty title="No scenarios" />} columns={[
        { head: "Scenario", wide: true, cell: (s) => <TextLink to={`/projects/${projectId}/scenarios/${s.id}`}>{s.title}</TextLink> }, { head: "Owners", cell: (s) => s.owners.join(", ") || "Nobody" }, { head: "Because of", cell: (s) => (s.source === "rule" ? `Rule in line ${s.line}` : s.source === "scenario" ? "Set on the scenario" : "–") },
      ]} /></Panel>
    </div>
  );
}
