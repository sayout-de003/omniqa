import { useId, useState } from "react";
import type { Assertion, ScenarioSpec, Step, Target } from "../api/types";
import { ACTIONS, ASSERTIONS, type FieldDef, newAction, newAssertion, newStep, problems } from "../lib/scenario";
import { lines, words } from "../lib/format";
import { Button, Check, SelectField, TextArea, TextField } from "./ui";

export const CATEGORIES = ["functional", "regression", "integration", "api", "ui", "accessibility", "visual", "security", "performance", "reliability", "compatibility", "data_integrity", "authorization", "session", "workflow", "negative", "boundary", "exploratory"];
const SEVERITIES = ["critical", "high", "medium", "low", "info"];
const orNull = (v: string) => (v.trim() ? v : null);

/** Keeps the typed text while it is not valid, and only passes on valid values. */
function Parsed({ label, value, onChange, format, parse, hint }: { label: string; value: unknown; onChange: (v: unknown) => void; format: (v: unknown) => string; parse: (s: string) => unknown; hint: string }) {
  const [text, setText] = useState(() => format(value));
  const [bad, setBad] = useState(false);
  return <TextArea label={label} mono rows={2} value={text} hint={hint} error={bad ? "This is not valid. The last valid value is kept." : null}
    onChange={(e) => { setText(e.target.value); try { onChange(parse(e.target.value)); setBad(false); } catch { setBad(true); } }} />;
}
const mapFormat = (v: unknown) => Object.entries((v ?? {}) as Record<string, string>).map(([k, x]) => `${k}: ${x}`).join("\n");
const mapParse = (s: string) => Object.fromEntries(lines(s).map((l) => { const i = l.indexOf(":"); if (i < 1) throw new Error(); return [l.slice(0, i).trim(), l.slice(i + 1).trim()]; }));
const numbersParse = (s: string) => { const n = s.split(/[\s,]+/).filter(Boolean).map(Number); if (n.some((x) => !Number.isInteger(x))) throw new Error(); return n.length ? n : null; };

function Fields({ defs, value, set }: { defs: FieldDef[]; value: Record<string, unknown>; set: (key: string, v: unknown) => void }) {
  return <>{defs.map((f) => {
    const v = value[f.key];
    if (typeof f.kind !== "string") return <SelectField key={f.key} label={f.label} value={String(v ?? f.initial)} onChange={(e) => set(f.key, e.target.value)}>{f.kind.map((o) => <option key={o} value={o}>{OP_LABELS[o] ?? o}</option>)}</SelectField>;
    if (f.kind === "bool") return <Check key={f.key} label={f.label} checked={Boolean(v)} onChange={(e) => set(f.key, e.target.checked)} />;
    if (f.kind === "number") return <TextField key={f.key} label={f.label} type="number" value={v == null ? "" : Number(v)} onChange={(e) => set(f.key, e.target.value === "" ? null : Number(e.target.value))} />;
    if (f.kind === "long") return <TextArea key={f.key} label={f.label} mono value={String(v ?? "")} onChange={(e) => set(f.key, f.initial === undefined ? orNull(e.target.value) : e.target.value)} />;
    if (f.kind === "json") return <Parsed key={f.key} label={f.label} value={v} onChange={(x) => set(f.key, x)} format={(x) => (x == null ? "" : JSON.stringify(x, null, 2))} parse={(s) => (s.trim() ? JSON.parse(s) : null)} hint="JSON" />;
    if (f.kind === "map") return <Parsed key={f.key} label={f.label} value={v} onChange={(x) => set(f.key, x)} format={mapFormat} parse={mapParse} hint="One “name: value” per line." />;
    if (f.kind === "numbers") return <Parsed key={f.key} label={f.label} value={v} onChange={(x) => set(f.key, x)} format={(x) => ((x as number[]) ?? []).join(", ")} parse={numbersParse} hint="Numbers separated by commas." />;
    return <TextField key={f.key} label={f.label} value={String(v ?? "")} required={f.required} onChange={(e) => set(f.key, f.initial === undefined ? orNull(e.target.value) : e.target.value)} />;
  })}</>;
}
const OP_LABELS: Record<string, string> = { eq: "equals", ne: "is not", lt: "less than", lte: "at most", gt: "more than", gte: "at least", contains: "contains", exists: "exists" };

const LOCATORS: [keyof Target, string][] = [["role", "Role"], ["name", "Name"], ["label", "Label"], ["text", "Text"], ["test_id", "Test id"], ["css", "CSS selector"]];
export function TargetFields({ value, onChange, optional }: { value: Target | null | undefined; onChange: (t: Target | null) => void; optional: boolean }) {
  return (
    <fieldset className="col-span-full rounded-md border border-line p-3">
      <legend className="px-1 text-muted">Element{optional && " (optional)"}. Role and name work best.</legend>
      <div className="grid gap-3 sm:grid-cols-3">{LOCATORS.map(([k, label]) => <TextField key={k} label={label} value={String(value?.[k] ?? "")}
        onChange={(e) => { const t = { ...value, [k]: orNull(e.target.value) }; onChange(optional && LOCATORS.every(([x]) => !t[x]) ? null : t); }} />)}</div>
    </fieldset>
  );
}

function CheckEditor({ value, onChange, onRemove, where }: { value: Assertion; onChange: (a: Assertion) => void; onRemove: () => void; where: string }) {
  const def = ASSERTIONS[value.kind];
  return (
    <div className="grid gap-3 border-l-2 border-accent pl-3 sm:grid-cols-3">
      <SelectField label="Check" value={value.kind} onChange={(e) => onChange(newAssertion(e.target.value))}>{Object.entries(ASSERTIONS).map(([k, d]) => <option key={k} value={k}>{d.label}</option>)}</SelectField>
      <Fields key={value.kind} defs={def?.fields ?? []} value={value} set={(k, v) => onChange({ ...value, [k]: v })} />
      <SelectField label="Severity if it fails" value={value.severity_if_failed ?? "medium"} onChange={(e) => onChange({ ...value, severity_if_failed: e.target.value as Assertion["severity_if_failed"] })}>{SEVERITIES.map((s) => <option key={s} value={s}>{words(s)}</option>)}</SelectField>
      <SelectField label="How sure is this rule" value={value.oracle ?? "heuristic"} onChange={(e) => onChange({ ...value, oracle: e.target.value as Assertion["oracle"] })}>
        <option value="specified">It is a requirement</option><option value="universal">Always wrong if it fails</option><option value="heuristic">A convention: report as a possible bug</option>
      </SelectField>
      {def?.target && <TargetFields value={value.target} optional={false} onChange={(target) => onChange({ ...value, target })} />}
      <div className="col-span-full"><Button look="quiet" onClick={onRemove} aria-label={`Remove check from ${where}`}>Remove check</Button></div>
    </div>
  );
}

export function Steps({ steps, onChange, name }: { steps: Step[]; onChange: (s: Step[]) => void; name: string }) {
  const set = (i: number, s: Step) => onChange(steps.map((x, j) => (j === i ? s : x)));
  const move = (i: number, d: number) => { const c = [...steps]; [c[i], c[i + d]] = [c[i + d], c[i]]; onChange(c); };
  return (
    <div className="grid gap-3">
      <ol className="grid gap-3">{steps.map((s, i) => {
        const def = ACTIONS[s.do.action], where = `${name} ${i + 1}`;
        return (
          <li key={i} className="grid gap-3 rounded-md border border-line p-3">
            <div className="flex flex-wrap items-center justify-between gap-2"><h3 className="font-medium">{where}</h3><div className="flex">
              <Button look="quiet" disabled={i === 0} aria-label={`Move ${where} up`} onClick={() => move(i, -1)}>↑</Button><Button look="quiet" disabled={i === steps.length - 1} aria-label={`Move ${where} down`} onClick={() => move(i, 1)}>↓</Button>
              <Button look="quiet" aria-label={`Remove ${where}`} onClick={() => onChange(steps.filter((_, j) => j !== i))}>Remove</Button></div></div>
            <div className="grid gap-3 sm:grid-cols-3">
              <TextField className="sm:col-span-2" label="Title" value={s.title} onChange={(e) => set(i, { ...s, title: e.target.value })} />
              <SelectField label="Action" value={s.do.action} onChange={(e) => set(i, { ...s, do: newAction(e.target.value) })}>{Object.entries(ACTIONS).map(([k, d]) => <option key={k} value={k}>{d.label}</option>)}</SelectField>
              <Fields key={s.do.action} defs={def?.fields ?? []} value={s.do} set={(k, v) => set(i, { ...s, do: { ...s.do, [k]: v } })} />
              {def?.target && <TargetFields value={s.do.target} optional={def.target === "optional"} onChange={(target) => set(i, { ...s, do: { ...s.do, target } })} />}
            </div>
            {s.assertions?.map((a, j) => <CheckEditor key={j} where={where} value={a} onChange={(v) => set(i, { ...s, assertions: s.assertions!.map((x, k) => (k === j ? v : x)) })} onRemove={() => set(i, { ...s, assertions: s.assertions!.filter((_, k) => k !== j) })} />)}
            <div className="flex flex-wrap items-center gap-4"><Button onClick={() => set(i, { ...s, assertions: [...(s.assertions ?? []), newAssertion("text_visible")] })}>Add check</Button>
              <Check label="Continue if this step fails" checked={s.optional ?? false} onChange={(e) => set(i, { ...s, optional: e.target.checked })} /></div>
          </li>);
      })}</ol>
      <div><Button onClick={() => onChange([...steps, newStep()])}>Add {name.toLowerCase()}</Button></div>
    </div>
  );
}

export function ScenarioEditor({ initial, onSave, busy, submit }: { initial: ScenarioSpec; onSave: (s: ScenarioSpec) => void; busy: boolean; submit: string }) {
  const [spec, setSpec] = useState(initial);
  const [raw, setRaw] = useState<string | null>(null);
  const [errors, setErrors] = useState<string[]>([]);
  const [version, setVersion] = useState(0); // remounts the fields after a JSON edit
  const id = useId();
  const set = <K extends keyof ScenarioSpec>(k: K, v: ScenarioSpec[K]) => setSpec((s) => ({ ...s, [k]: v }));
  const parse = (): ScenarioSpec | null => {
    if (raw === null) return spec;
    try {
      const v = JSON.parse(raw);
      if (typeof v !== "object" || v === null || !Array.isArray(v.steps)) throw new Error();
      return v;
    } catch { setErrors(["The JSON is not a valid scenario."]); return null; }
  };
  const toggle = () => {
    if (raw === null) return setRaw(JSON.stringify(spec, null, 2));
    const v = parse();
    if (v) { setSpec(v); setRaw(null); setErrors([]); setVersion(version + 1); }
  };
  const save = () => {
    const v = parse();
    if (!v) return;
    const p = problems(v);
    setErrors(p);
    if (p.length) document.getElementById(id)?.focus(); else onSave(v);
  };
  return (
    <form className="grid gap-5" noValidate onSubmit={(e) => { e.preventDefault(); save(); }}>
      <div id={id} tabIndex={-1} role="alert" className="outline-none">{errors.length > 0 && <div className="rounded-md border border-bad p-3"><p className="font-medium text-bad">Fix this before saving</p><ul className="list-disc pl-5">{errors.map((e) => <li key={e}>{e}</li>)}</ul></div>}</div>
      <div><Button onClick={toggle}>{raw === null ? "Edit as JSON" : "Edit as form"}</Button></div>
      {raw !== null ? <TextArea label="Scenario JSON" mono rows={28} spellCheck={false} value={raw} onChange={(e) => setRaw(e.target.value)} /> : (
        <div key={version} className="grid gap-5">
          <div className="grid gap-4 sm:grid-cols-3">
            <TextField className="sm:col-span-3" label="Title" value={spec.title} maxLength={300} onChange={(e) => set("title", e.target.value)} />
            <TextArea className="sm:col-span-3" label="Objective" value={spec.objective ?? ""} onChange={(e) => set("objective", e.target.value)} />
            <SelectField label="Category" value={spec.category} onChange={(e) => set("category", e.target.value)}>{CATEGORIES.map((c) => <option key={c} value={c}>{words(c)}</option>)}</SelectField>
            <SelectField label="Risk" value={spec.risk ?? "medium"} onChange={(e) => set("risk", e.target.value as ScenarioSpec["risk"])}>{SEVERITIES.map((c) => <option key={c} value={c}>{words(c)}</option>)}</SelectField>
            <SelectField label="Priority" value={spec.priority ?? 3} onChange={(e) => set("priority", Number(e.target.value))}>{[1, 2, 3, 4, 5].map((p) => <option key={p} value={p}>{p}{p === 1 ? " (first)" : p === 5 ? " (last)" : ""}</option>)}</SelectField>
            <SelectField label="Runs in" value={spec.adapter} onChange={(e) => set("adapter", e.target.value)}><option value="browser">Browser</option><option value="api">API client</option><option value="desktop">Desktop application</option></SelectField>
            <TextField label="Signed in as" value={spec.user_role ?? ""} placeholder="Nobody (guest)" onChange={(e) => set("user_role", orNull(e.target.value))} />
            <div className="sm:col-span-3"><Check label="Changes data" hint="Skipped when autonomy is Observe." checked={spec.mutates_state ?? false} onChange={(e) => set("mutates_state", e.target.checked)} />
              <Check label="Deletes data or cannot be undone" hint="Needs approval." checked={spec.destructive ?? false} onChange={(e) => set("destructive", e.target.checked)} /></div>
          </div>
          <section aria-label="Steps" className="grid gap-3"><h2 className="font-semibold">Steps</h2><p className="text-muted">Use {"{{unique}}"} for a new random value in each run.</p><Steps name="Step" steps={spec.steps} onChange={(s) => set("steps", s)} /></section>
          <section aria-label="Cleanup" className="grid gap-3"><h2 className="font-semibold">Cleanup</h2><p className="text-muted">Runs at the end, even after a failure.</p><Steps name="Cleanup step" steps={spec.cleanup ?? []} onChange={(s) => set("cleanup", s)} /></section>
        </div>)}
      <div><Button type="submit" look="primary" busy={busy}>{submit}</Button></div>
    </form>
  );
}
