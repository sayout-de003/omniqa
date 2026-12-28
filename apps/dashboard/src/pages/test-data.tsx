import { type FormEvent, useState } from "react";
import { useNavigate, useParams } from "react-router";
import { ep } from "../api/endpoints";
import { asList, useAction, useCan, useGet, useList } from "../api/hooks";
import type { Dataset, DatasetContent, DatasetDetail, DatasetKind, DatasetVersion, Step } from "../api/types";
import { Steps } from "../components/scenario-editor";
import { Button, Code, Confirm, Empty, Facts, FormError, ListTable, Load, Note, PageHeader, Panel, SelectField, Table, Tag, TextArea, TextField, TextLink, Time } from "../components/ui";
import { num, words } from "../lib/format";
import { reportValue } from "../lib/report";
import { emptyContent, FIXED, type FieldRow, GENERATORS, hasRange, hasSteps, KINDS, newField, reference, toFields, toRows } from "../lib/test-data";
import { useProjectId } from "./project";

export function TestData() {
  const id = useProjectId();
  const can = useCan()("scenarios:write");
  const [kind, setKind] = useState("");
  const [adding, setAdding] = useState(false);
  const q = useList<Dataset>(ep.testData(id), { kind });
  return (
    <>
      <PageHeader title="Test data" meta="Made-up values and steps that scenarios can use. Never real personal data." actions={can && !adding && <Button look="primary" onClick={() => setAdding(true)}>Add test data</Button>} />
      {adding && <div className="mb-4"><NewDataset projectId={id} cancel={() => setAdding(false)} /></div>}
      <Panel flush>
        <div className="border-b border-line p-4"><SelectField className="max-w-56" label="Type" value={kind} onChange={(e) => setKind(e.target.value)}><option value="">All</option>{Object.entries(KINDS).map(([k, x]) => <option key={k} value={k}>{x.label}</option>)}</SelectField></div>
        <ListTable q={q} label="Test data" empty={<Empty title="No test data">{kind ? "Nothing of this type." : "Without it, scenarios use the values that are written in their steps."}</Empty>} columns={[
          { head: "Name", wide: true, cell: (d) => <><TextLink to={d.id}>{d.name}</TextLink>{d.description && <p className="text-muted">{d.description}</p>}</> },
          { head: "Type", cell: (d) => KINDS[d.kind].label }, { head: "Role", cell: (d) => d.role ?? "–" }, { head: "Version", right: true, cell: (d) => num(d.current_version) }, { head: "Changed", cell: (d) => <Time value={d.updated_at} /> },
        ]} />
      </Panel>
    </>
  );
}

function NewDataset({ projectId, cancel }: { projectId: string; cancel: () => void }) {
  const navigate = useNavigate();
  const [kind, setKind] = useState<DatasetKind>("template");
  const [head, setHead] = useState({ name: "", description: "", role: "" });
  const a = useAction<DatasetDetail>({ quiet: true, done: "Test data added", onSuccess: (d) => navigate(`/projects/${projectId}/test-data/${d.id}`) });
  return (
    <Panel title="Add test data" actions={<Button look="quiet" onClick={cancel}>Cancel</Button>}>
      <div className="grid gap-4">
        <div className="grid gap-4 sm:grid-cols-2">
          <SelectField label="Type" value={kind} hint={KINDS[kind].text} onChange={(e) => setKind(e.target.value as DatasetKind)}>{Object.entries(KINDS).map(([k, x]) => <option key={k} value={k}>{x.label}</option>)}</SelectField>
          <TextField label="Name" value={head.name} maxLength={60} placeholder="customers" onChange={(e) => setHead({ ...head, name: e.target.value })} hint="Small letters, digits, _ and -. It cannot change later." error={a.error?.fields.name} />
          {kind === "persona" && <TextField label="Role" value={head.role} maxLength={60} placeholder="customer" onChange={(e) => setHead({ ...head, role: e.target.value })} hint="The role of a test account, or guest." error={a.error?.fields.role} />}
          <TextField label="Description (optional)" value={head.description} maxLength={1000} onChange={(e) => setHead({ ...head, description: e.target.value })} />
        </div>
        <ContentEditor key={kind} projectId={projectId} kind={kind} name={head.name} initial={emptyContent(kind)} seed={1} busy={a.isPending} submit="Add test data"
          onSave={(content, seed) => a.mutate({ path: ep.testData(projectId), body: { kind, name: head.name.trim(), description: head.description, role: kind === "persona" ? head.role.trim() || null : null, content, seed } })} />
        <FormError error={a.error} />
      </div>
    </Panel>
  );
}

/** Edits the content of any type. Nothing is stored before `onSave`; the preview asks the server for the exact values. */
function ContentEditor({ projectId, kind, name, initial, seed: firstSeed, busy, submit, onSave }: { projectId: string; kind: DatasetKind; name: string; initial: DatasetContent; seed: number; busy: boolean; submit: string; onSave: (c: DatasetContent, seed: number) => void }) {
  const [json, setJson] = useState(() => JSON.stringify(initial.rows ?? [], null, 2));
  const [fields, setFields] = useState<FieldRow[]>(() => toRows(initial.fields));
  const [count, setCount] = useState(String(initial.count ?? 1));
  const [steps, setSteps] = useState<Step[]>(initial.steps ?? []);
  const [seed, setSeed] = useState(String(firstSeed));
  const [problem, setProblem] = useState("");
  const preview = useAction<{ rows: Record<string, unknown>[] }>({ quiet: true });
  const content = (): DatasetContent | null => {
    try {
      setProblem("");
      if (hasSteps(kind)) { if (!steps.length) throw new Error("Add at least one step."); return { steps }; }
      if (kind === "dataset") {
        let rows: unknown;
        try { rows = JSON.parse(json); } catch { throw new Error("The rows are not valid JSON."); }
        if (!Array.isArray(rows) || !rows.length || rows.some((r) => typeof r !== "object" || r === null || Array.isArray(r))) throw new Error("Write a list with at least one row, such as [{\"sku\": \"A-1\"}].");
        return { rows };
      }
      if (!fields.length) throw new Error("Add at least one field.");
      return { fields: toFields(fields), count: kind === "persona" ? 1 : Number(count) };
    } catch (e) { setProblem((e as Error).message); return null; }
  };
  const set = (i: number, v: Partial<FieldRow>) => setFields(fields.map((f, j) => (j === i ? { ...f, ...v } : f)));
  const save = (e: FormEvent) => { e.preventDefault(); const c = content(); if (c) onSave(c, Number(seed)); };
  const show = () => { const c = content(); if (c) preview.mutate({ path: ep.testDataPreview(projectId), body: { kind, name: name.trim() || "preview", content: c, seed: Number(seed) } }); };
  return (
    <form className="grid gap-4" onSubmit={save}>
      {hasSteps(kind) ? <Steps steps={steps} onChange={setSteps} name="Step" /> : kind === "dataset"
        ? <TextArea label="Rows" mono rows={8} value={json} onChange={(e) => setJson(e.target.value)} hint={'A JSON list with one object per row. For a made-up value, write {"generate": {"kind": "email"}}.'} />
        : <fieldset className="grid gap-3"><legend className="mb-1 font-medium">Fields</legend>
          {fields.map((f, i) => (
            <div key={i} className="grid items-start gap-3 border-l-2 border-line pl-3 sm:grid-cols-3">
              <TextField label="Field" required value={f.name} maxLength={60} pattern="[A-Za-z_][A-Za-z0-9_\-]*" title="Letters, digits, _ and -" onChange={(e) => set(i, { name: e.target.value })} />
              <SelectField label="Value" value={f.kind} onChange={(e) => set(i, { kind: e.target.value })}><optgroup label="Made up">{Object.entries(GENERATORS).map(([k, l]) => <option key={k} value={k}>{l}</option>)}</optgroup><optgroup label="Fixed">{Object.entries(FIXED).map(([k, l]) => <option key={k} value={k}>{l}</option>)}</optgroup></SelectField>
              {f.kind === "text" && <TextField label="Text" value={f.value} onChange={(e) => set(i, { value: e.target.value })} />}
              {f.kind === "number" && <TextField label="Number" type="number" step="any" required value={f.value} onChange={(e) => set(i, { value: e.target.value })} />}
              {f.kind === "pattern" && <TextField label="Pattern" required maxLength={100} value={f.value} placeholder="ORD-####" hint="# is a digit, ? is a letter." onChange={(e) => set(i, { value: e.target.value })} />}
              {f.kind === "choice" && <TextArea label="List" required value={f.value} hint="One per line." onChange={(e) => set(i, { value: e.target.value })} />}
              {hasRange(f.kind) && <div className="grid grid-cols-2 gap-2"><TextField label={f.kind === "date" ? "From day" : "From"} type="number" step={f.kind === "decimal" ? "any" : 1} value={f.min} onChange={(e) => set(i, { min: e.target.value })} hint={f.kind === "date" ? "Days after 1 Jan 2026" : undefined} /><TextField label={f.kind === "date" ? "To day" : "To"} type="number" step={f.kind === "decimal" ? "any" : 1} value={f.max} onChange={(e) => set(i, { max: e.target.value })} /></div>}
              <div className="col-span-full"><Button look="quiet" aria-label={`Remove field ${f.name || i + 1}`} onClick={() => setFields(fields.filter((_, j) => j !== i))}>Remove field</Button></div>
            </div>))}
          <div><Button disabled={fields.length >= 50} onClick={() => setFields([...fields, newField()])}>Add field</Button></div></fieldset>}
      {!hasSteps(kind) && <div className="grid gap-4 sm:grid-cols-2">
        {kind === "template" && <TextField label="Number of rows" type="number" required min={1} max={200} value={count} onChange={(e) => setCount(e.target.value)} />}
        <TextField label="Seed" type="number" required min={0} max={2147483647} value={seed} onChange={(e) => setSeed(e.target.value)} hint="The same seed always gives the same values." /></div>}
      {problem && <p role="alert" className="rounded-md border border-bad px-3 py-2 text-bad">{problem}</p>}
      <FormError error={preview.error} />
      <div className="flex flex-wrap gap-2"><Button type="submit" look="primary" busy={busy}>{submit}</Button>{!hasSteps(kind) && <Button busy={preview.isPending} onClick={show}>Preview</Button>}</div>
      {preview.data && <section><h3 className="mb-2 font-medium">Preview, not stored</h3><Values rows={preview.data.rows} /></section>}
    </form>
  );
}
function Values({ rows }: { rows: Record<string, unknown>[] }) {
  if (!rows.length) return <p className="p-4 text-muted">No values.</p>;
  const names = [...new Set(rows.flatMap((r) => Object.keys(r)))];
  return <Table label="Values" rows={rows.map((v, i) => ({ id: String(i), v }))} columns={[{ head: "Row", right: true, cell: (r) => num(Number(r.id) + 1) }, ...names.map((n) => ({ head: `Field ${n}`, cell: (r: { id: string; v: Record<string, unknown> }) => reportValue(r.v[n]) }))]} />;
}

export function DatasetPage() {
  const { datasetId } = useParams();
  const q = useGet<DatasetDetail>(ep.dataset(datasetId!));
  return <Load q={q}>{(d) => <View d={d} />}</Load>;
}
function View({ d }: { d: DatasetDetail }) {
  const projectId = useProjectId();
  const base = `/projects/${projectId}`;
  const can = useCan()("scenarios:write");
  const navigate = useNavigate();
  const versions = useGet<DatasetVersion[]>(ep.datasetVersions(d.id));
  const [editing, setEditing] = useState<{ content: DatasetContent; seed: number; from: number } | null>(null);
  const save = useAction({ quiet: true, done: "Saved as a new version", onSuccess: () => setEditing(null) });
  const remove = useAction({ done: "Test data deleted", onSuccess: () => navigate(`${base}/test-data`) });
  const first = Object.keys(d.rows[0] ?? {})[0];
  return (
    <>
      <PageHeader title={d.name} back={{ to: `${base}/test-data`, label: "Test data" }} meta={<><span>{KINDS[d.kind].label}</span>{d.role && <span>Role: {d.role}</span>}<span>Version {d.current_version}</span></>}
        actions={can && !editing && <><Button onClick={() => { save.reset(); setEditing({ content: d.content, seed: d.seed, from: d.current_version }); }}>Edit</Button>
          <Confirm label="Delete" disabled={d.used_by.length > 0} title={`Delete ${d.name}?`} text="All its versions are deleted." confirm="Delete test data" onConfirm={() => remove.mutate({ method: "DELETE", path: ep.dataset(d.id) })} /></>} />
      {d.description && <p className="mb-4 max-w-prose">{d.description}</p>}
      <div className="grid gap-4 xl:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]">
        {editing ? <Panel title={editing.from === d.current_version ? "Edit" : `Edit, starting from version ${editing.from}`} actions={<Button look="quiet" onClick={() => setEditing(null)}>Discard changes</Button>}><div className="grid gap-4">
          {hasSteps(d.kind) && <Note>Scenarios keep the steps they have. Apply these steps to a scenario again after you save.</Note>}
          <ContentEditor key={editing.from} projectId={projectId} kind={d.kind} name={d.name} initial={editing.content} seed={editing.seed} busy={save.isPending} submit="Save new version" onSave={(content, seed) => save.mutate({ path: ep.datasetVersions(d.id), body: { content, seed, expected_version: d.current_version } })} />
          <FormError error={save.error} /></div></Panel>
          : hasSteps(d.kind) ? <Panel title="Steps"><ol className="list-decimal pl-5">{d.content.steps?.map((s, i) => <li key={i}>{s.title || words(s.do.action)}</li>)}</ol></Panel>
            : <Panel title="Values that scenarios get" flush><Values rows={d.rows} />{first && <p className="border-t border-line p-4 text-muted">In a scenario, write <Code>{reference(d.kind, d.name, first)}</Code>.{d.kind !== "persona" && d.rows.length > 1 && <> For the second row: <Code>{`{{data.${d.name}.2.${first}}}`}</Code>.</>}</p>}</Panel>}
        <div className="grid content-start gap-4">
          <Panel title="Used by">{d.used_by.length ? <ul className="grid gap-1">{d.used_by.map((s) => <li key={s.id}><TextLink to={`${base}/scenarios/${s.id}`}>{s.title}</TextLink></li>)}</ul> : <p className="text-muted">No scenario uses it yet.</p>}{d.used_by.length > 0 && can && <p className="mt-2 text-xs text-muted">It can be deleted when nothing uses it.</p>}</Panel>
          <Panel title="Versions" flush><ListTable q={asList({ ...versions, data: versions.data?.map((v) => ({ ...v, id: String(v.version) })) })} label="Versions" empty={<Empty title="No versions" />} columns={[
            { head: "Version", cell: (v) => <>{num(v.version)} {v.version === d.current_version && <Tag>Current</Tag>}</> }, { head: "Saved", cell: (v) => <Time value={v.created_at} /> },
            { head: "Actions", cell: (v) => can && v.version !== d.current_version && <Button look="quiet" aria-label={`Start from version ${v.version}`} onClick={() => { save.reset(); setEditing({ content: v.content, seed: v.seed, from: v.version }); }}>Start from this</Button> },
          ]} /></Panel>
          {!hasSteps(d.kind) && <Panel title="Details"><Facts items={[["Seed", num(d.seed)], ["Rows", num(d.rows.length)]]} /></Panel>}
        </div>
      </div>
    </>
  );
}
