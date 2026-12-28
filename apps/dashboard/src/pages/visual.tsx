import { useState } from "react";
import { ep } from "../api/endpoints";
import { useAction, useCan, useGet, useList } from "../api/hooks";
import type { Environment, Run, VisualBaseline, VisualCandidate } from "../api/types";
import { EvidenceView } from "../components/evidence";
import { Button, Code, Confirm, Dialog, Empty, Facts, ListTable, Load, PageHeader, Panel, SelectField, Status, Table, Time } from "../components/ui";
import { plural } from "../lib/format";
import { useProjectId } from "./project";

/** "1280x720;dark" -> "1280 × 720, dark" */
export function viewName(view: string) {
  const [size, ...more] = view.split(";");
  return [size.replace("x", " × "), ...more.map((m) => (m === "reduced-motion" ? "less motion" : m.startsWith("c-") ? "one component" : m))].join(", ");
}
const states: Record<VisualCandidate["status"], [string, string]> = { new: ["observed", "Nothing to compare with"], same: ["passed", "Same"], changed: ["partial", "Changed"], approved: ["approved", "Is the baseline"] };

/** The pictures a run took, and whether each still looks like its baseline. */
export function Pictures({ run }: { run: Run }) {
  const can = useCan()("scenarios:approve");
  const q = useGet<VisualCandidate[]>(ep.visualCandidates(run.id));
  const [picked, setPicked] = useState<string[]>([]);
  const [open, setOpen] = useState<VisualCandidate | null>(null);
  const approve = useAction({ done: "Baselines approved", onSuccess: () => { setPicked([]); setOpen(null); } });
  const send = (ids: string[]) => approve.mutate({ path: ep.baselines(run.project_id), body: { evidence_ids: ids } });
  return (
    <Load q={q}>{(all) => {
      const ready = all.filter((c) => c.status !== "approved");
      return !all.length ? <Empty title="No pictures to compare">Visual checks of a run take them.</Empty> : <>
        {can && ready.length > 0 && <div className="flex flex-wrap items-center gap-2 border-b border-line px-4 py-2">
          <Confirm look="plain" label={`Approve ${plural(picked.length, "picture")}`} disabled={!picked.length} busy={approve.isPending} title="Use these pictures as baselines?" confirm="Approve" text="Later runs are compared with them. Earlier baselines of the same pages are replaced." onConfirm={() => send(picked.slice(0, 200))} />
          <Button look="quiet" onClick={() => setPicked(picked.length ? [] : ready.slice(0, 200).map((c) => c.evidence_id))}>{picked.length ? "Clear selection" : "Select all"}</Button>
          {ready.length > 200 && <span className="text-muted">At most 200 at a time.</span>}</div>}
        <Table label="Pictures" rows={all.map((c) => ({ ...c, id: c.evidence_id }))} columns={[
          ...(can ? [{ head: "Select", cell: (c: VisualCandidate) => c.status !== "approved" && <input type="checkbox" className="size-4 accent-accent" aria-label={`Select ${c.url}, ${viewName(c.view)}`} checked={picked.includes(c.evidence_id)} onChange={(e) => setPicked(e.target.checked ? [...picked, c.evidence_id] : picked.filter((x) => x !== c.evidence_id))} /> }] : []),
          { head: "Page", wide: true, cell: (c) => <><button className="text-left text-accent underline underline-offset-2" onClick={() => setOpen(c)}>{c.url}</button>{c.component && <p className="text-muted">Component <Code>{c.component}</Code></p>}</> },
          { head: "View", cell: (c) => viewName(c.view) }, { head: "Signed in as", cell: (c) => c.role ?? "Guest" }, { head: "Result", cell: (c) => <Status value={states[c.status][0]} label={states[c.status][1]} /> },
        ]} />
        <Dialog title={open ? `${open.url}, ${viewName(open.view)}` : ""} open={open !== null} onClose={() => setOpen(null)}>{open && <div className="grid gap-6">
          <Status value={states[open.status][0]} label={states[open.status][1]} />
          {open.diff_evidence_id && <section><h3 className="mb-2 font-medium">Difference</h3><EvidenceView id={open.diff_evidence_id} /></section>}
          <section><h3 className="mb-2 font-medium">In this run</h3><EvidenceView id={open.evidence_id} /></section>
          {open.baseline_evidence_id && open.baseline_evidence_id !== open.evidence_id && <section><h3 className="mb-2 font-medium">Baseline now</h3><EvidenceView id={open.baseline_evidence_id} /></section>}
          {can && open.status !== "approved" && <div><Button look="primary" busy={approve.isPending} onClick={() => send([open.evidence_id])}>Use as baseline</Button></div>}</div>}</Dialog>
      </>;
    }}</Load>
  );
}

export function VisualBaselines() {
  const id = useProjectId();
  const can = useCan()("scenarios:approve");
  const [env, setEnv] = useState("");
  const [open, setOpen] = useState<VisualBaseline | null>(null);
  const envs = useList<Environment>(ep.environments(id));
  const q = useList<VisualBaseline>(ep.baselines(id), { environment_id: env });
  const remove = useAction({ done: "Baseline deleted" });
  return (
    <>
      <PageHeader title="Visual baselines" back={{ to: `/projects/${id}/runs`, label: "Test runs" }} meta="Approved pictures that later runs are compared with. Approve new ones in a run, under Pictures." />
      <Panel flush>
        <div className="border-b border-line p-4"><SelectField className="max-w-56" label="Environment" value={env} onChange={(e) => setEnv(e.target.value)}><option value="">All</option>{envs.items.map((e) => <option key={e.id} value={e.id}>{e.name}</option>)}</SelectField></div>
        <ListTable q={q} label="Visual baselines" empty={<Empty title="No baselines">Until one is approved, a run only takes pictures and cannot tell whether a page changed.</Empty>} columns={[
          { head: "Page", wide: true, cell: (b) => <button className="text-left text-accent underline underline-offset-2" onClick={() => setOpen(b)}>{b.url}</button> }, { head: "View", cell: (b) => viewName(b.view) }, { head: "Environment", cell: (b) => envs.items.find((e) => e.id === b.environment_id)?.name ?? "–" }, { head: "Approved", cell: (b) => <Time value={b.updated_at} /> },
          { head: "Actions", cell: (b) => can && <Confirm look="quiet" label="Delete" title="Delete this baseline?" text="The page is no longer compared until someone approves a new picture." confirm="Delete baseline" onConfirm={() => remove.mutate({ method: "DELETE", path: ep.baseline(b.id) })} /> },
        ]} />
      </Panel>
      <Dialog title={open?.url ?? ""} open={open !== null} onClose={() => setOpen(null)}>{open && <div className="grid gap-4"><Facts items={[["View", viewName(open.view)]]} /><EvidenceView id={open.evidence_id} /></div>}</Dialog>
    </>
  );
}
