import { useState } from "react";
import { ep } from "../api/endpoints";
import { useAction, useCan, useGet, useList } from "../api/hooks";
import type { Coverage, Feature } from "../api/types";
import { StartRun } from "../components/start-run";
import { Button, ConfidenceTag, Dialog, Empty, Failed, Field, FormError, ListTable, Loading, PageHeader, Panel, SelectField, Status, Table, Tag, TextArea, TextField, TextLink, Time, control } from "../components/ui";
import { num, plural, words } from "../lib/format";
import { asTree } from "../lib/values";
import { useProjectId } from "./project";

export function CoverageView({ coverage: c }: { coverage: Coverage }) {
  const rows: { id: string; done: number; total: number }[] = [
    { id: "Features seen running", done: c.features.seen_running, total: c.features.total },
    { id: "Features with a scenario", done: c.features.with_scenarios, total: c.features.total },
    { id: "Features exercised by a run", done: c.features.exercised, total: c.features.total },
    { id: "Scenarios run at least once", done: c.scenarios.executed, total: c.scenarios.total },
    { id: "Controls explored", done: c.controls.explored, total: c.controls.discovered },
    { id: "Source routes seen running", done: c.source_routes.seen_running, total: c.source_routes.total },
  ];
  return (
    <>
      <Table label="Coverage" rows={rows} columns={[
        { head: "Measure", cell: (r) => r.id },
        { head: "Measured", right: true, cell: (r) => (r.total ? `${num(r.done)} of ${num(r.total)}` : "None found") },
      ]} />
      <p className="border-t border-line p-4 text-muted">Last discovery: <Time value={c.last_discovery_at} />.{c.stop_reason && ` It stopped because: ${words(c.stop_reason).toLowerCase()}.`}</p>
      {c.not_exercised.length > 0 && <details className="border-t border-line p-4"><summary className="cursor-pointer font-medium">{plural(c.not_exercised.length, "feature")} not exercised</summary><ul className="mt-2 grid gap-1">{c.not_exercised.map((f) => <li key={f.id}>{f.name}</li>)}</ul></details>}
    </>
  );
}

export function Discovery() {
  const id = useProjectId();
  const can = useCan();
  const [filter, setFilter] = useState({ q: "", review: "", status: "" });
  const [picked, setPicked] = useState<string[]>([]);
  const [editing, setEditing] = useState<Feature | null>(null);
  const [merging, setMerging] = useState(false);
  const q = useList<Feature>(ep.features(id), { review: filter.review, status: filter.status, q: filter.q, limit: 200 });
  const coverage = useGet<Coverage>(ep.coverage(id));
  const patch = useAction();
  const edit = can("projects:write");
  const review = (f: Feature, r: Feature["review"]) => patch.mutate({ method: "PATCH", path: ep.feature(id, f.id), body: { review: r } });
  const tree = asTree(q.items);
  const depth = new Map(tree.map((t) => [t.item.id, t.depth]));
  const name = new Map(q.items.map((f) => [f.id, f.name]));
  const selected = q.items.filter((f) => picked.includes(f.id));
  return (
    <>
      <PageHeader title="Discovery" meta="What OmniQA has found in this application, and where it saw it."
        actions={<StartRun projectId={id} kind="discovery" label="Discover" />} />
      <div className="grid gap-4 xl:grid-cols-[minmax(0,3fr)_minmax(0,1fr)]">
        <Panel title="Features" flush actions={selected.length > 1 && edit && <Button onClick={() => setMerging(true)}>Merge {selected.length} features</Button>}>
          <div className="grid gap-3 border-b border-line p-4 sm:grid-cols-3">
            <TextField label="Search" type="search" value={filter.q} onChange={(e) => setFilter({ ...filter, q: e.target.value })} />
            <SelectField label="Review" value={filter.review} onChange={(e) => setFilter({ ...filter, review: e.target.value })}><option value="">All</option>{["pending", "approved", "excluded", "merged"].map((x) => <option key={x} value={x}>{words(x)}</option>)}</SelectField>
            <SelectField label="Status" value={filter.status} onChange={(e) => setFilter({ ...filter, status: e.target.value })}><option value="">All</option>{["observed", "inferred", "needs_validation", "verified", "rejected"].map((x) => <option key={x} value={x}>{words(x)}</option>)}</SelectField>
          </div>
          <ListTable q={{ ...q, items: tree.map((t) => t.item) }} label="Features" empty={<Empty title="No features found">{Object.values(filter).some(Boolean) ? "Nothing matches these filters." : "Start a discovery to map the application."}</Empty>} columns={[
            ...(edit ? [{ head: "Select", cell: (f: Feature) => <input type="checkbox" className="size-4 accent-accent" aria-label={`Select ${f.name}`} checked={picked.includes(f.id)} onChange={(e) => setPicked(e.target.checked ? [...picked, f.id] : picked.filter((x) => x !== f.id))} /> }] : []),
            { head: "Feature", wide: true, cell: (f) => <div className={depth.get(f.id) ? "border-l-2 border-line pl-3" : undefined} style={{ marginLeft: `${Math.max(0, (depth.get(f.id) ?? 0) - 0.5) * 1.5}rem` }}>{depth.get(f.id) ? <span className="sr-only">Part of {name.get(f.parent_id!)}: </span> : null}{f.name}{f.description && <p className="text-muted">{f.description}</p>}<TextLink className="text-xs" to={`../graph?feature=${f.id}`}>Show in architecture</TextLink></div> },
            { head: "Seen in", cell: (f) => <span className="flex gap-1">{f.sources.map((s) => <Tag key={s}>{s === "llm" ? "AI" : words(s)}</Tag>)}</span> },
            { head: "Confidence", cell: (f) => <ConfidenceTag value={f.confidence} /> }, { head: "Status", cell: (f) => <Status value={f.status} /> },
            { head: "Roles", cell: (f) => f.roles.join(", ") || "–" }, { head: "Last seen", cell: (f) => <Time value={f.last_observed_at} /> },
            { head: "Review", cell: (f) => <div className="flex items-center gap-1"><span>{words(f.review)}</span>{edit && f.review !== "merged" && <>
              {f.review !== "approved" && <Button look="quiet" onClick={() => review(f, "approved")}>Approve</Button>}
              {f.review !== "excluded" && <Button look="quiet" onClick={() => review(f, "excluded")}>Exclude</Button>}
              <Button look="quiet" onClick={() => setEditing(f)}>Edit</Button></>}</div> },
          ]} />
        </Panel>
        <Panel title="Coverage" flush className="self-start">
          {coverage.data ? <CoverageView coverage={coverage.data} /> : coverage.error ? <Failed error={coverage.error} retry={() => void coverage.refetch()} /> : <Loading />}
          <p className="border-t border-line p-4 text-xs text-muted">These are separate measures and are not combined into one score. Something OmniQA has not found is not counted.</p>
        </Panel>
      </div>
      <Dialog title="Edit feature" open={editing !== null} onClose={() => setEditing(null)}>{editing && <EditFeature projectId={id} feature={editing} done={() => setEditing(null)} />}</Dialog>
      <Dialog title="Merge features" open={merging} onClose={() => setMerging(false)}><Merge projectId={id} features={selected} done={() => { setMerging(false); setPicked([]); }} /></Dialog>
    </>
  );
}

function EditFeature({ projectId, feature, done }: { projectId: string; feature: Feature; done: () => void }) {
  const a = useAction({ quiet: true, done: "Feature saved", onSuccess: done });
  return (
    <form className="grid gap-4" onSubmit={(e) => { e.preventDefault(); a.mutate({ method: "PATCH", path: ep.feature(projectId, feature.id), body: Object.fromEntries(new FormData(e.currentTarget)) }); }}>
      <TextField label="Name" name="name" defaultValue={feature.name} required maxLength={200} /><TextArea label="Description" name="description" defaultValue={feature.description} />
      <SelectField label="Business risk" name="risk" defaultValue={feature.risk} hint="Riskier features are tested first.">{["critical", "high", "medium", "low"].map((x) => <option key={x} value={x}>{words(x)}</option>)}</SelectField>
      <FormError error={a.error} /><Button type="submit" look="primary" busy={a.isPending}>Save feature</Button>
    </form>
  );
}
function Merge({ projectId, features, done }: { projectId: string; features: Feature[]; done: () => void }) {
  const [keep, setKeep] = useState(features[0]?.id);
  const a = useAction({ quiet: true });
  const go = async () => {
    try {
      for (const f of features) if (f.id !== keep) await a.mutateAsync({ method: "PATCH", path: ep.feature(projectId, f.id), body: { merge_into_id: keep } });
      done();
    } catch { /* shown below */ }
  };
  return (
    <div className="grid gap-4">
      <Field label="Keep this feature" hint="The others point to it from now on.">{(p) => <select {...p} className={control} value={keep} onChange={(e) => setKeep(e.target.value)}>{features.map((f) => <option key={f.id} value={f.id}>{f.name}</option>)}</select>}</Field>
      <FormError error={a.error} /><Button look="primary" busy={a.isPending} onClick={() => void go()}>Merge features</Button>
    </div>
  );
}
