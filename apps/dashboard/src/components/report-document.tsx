import type { Params } from "../api/client";
import { download } from "../api/hooks";
import type { Basis, ReportDocument } from "../api/types";
import { dateTime, num } from "../lib/format";
import { reportValue } from "../lib/report";
import { useToast } from "./toast";
import { Button, Panel, Table, Tag } from "./ui";

const FORMATS = [["pdf", "PDF"], ["html", "HTML"], ["csv", "CSV"], ["json", "JSON"]] as const;
export function Downloads({ path, name, params }: { path: string; name: string; params: Params }) {
  const toast = useToast();
  return <>{FORMATS.map(([k, l]) => <Button key={k} onClick={() => void download(path, `omniqa-${name}.${k}`, { ...params, format: k, download: true }).catch((e: Error) => toast(e.message, "bad"))}>Download {l}</Button>)}</>;
}

/** The API says for every value whether it was measured or inferred. This shows exactly that. */
export const BasisTag = ({ value }: { value: Basis }) => (value === "inferred"
  ? <span title="Concluded from source code, from correlation or by a model" className="inline-block rounded-sm border border-dashed border-info px-1.5 text-xs leading-5 text-info">Inferred</span>
  : <Tag>Measured</Tag>);

export function DocumentView({ d }: { d: ReportDocument }) {
  return (
    <div className="grid gap-4">
      <p className="text-muted">{dateTime(d.period.from)} to {dateTime(d.period.to)}. Made {dateTime(d.generated_at)}.</p>
      {d.sections.map((s) => (
        <Panel key={s.key} title={s.title} actions={<BasisTag value={s.basis} />} flush>
          {s.note && <p className="border-b border-line p-4 text-muted">{s.note}</p>}
          {s.figures.length > 0 && <dl className="grid grid-cols-2 border-b border-line md:grid-cols-4">{s.figures.map((f) => (
            <div key={f.key} className="min-w-0 px-4 py-3"><dt className="text-muted">{f.label}{f.basis !== s.basis && <> <BasisTag value={f.basis} /></>}</dt><dd className="text-lg font-semibold wrap-anywhere">{reportValue(f.value, f.unit, f.key)}</dd>{f.note && <dd className="text-xs text-muted">{f.note}</dd>}</div>))}</dl>}
          {s.columns.length > 0 && (s.rows.length ? <Table label={s.title} rows={s.rows.map((v, i) => ({ id: String(i), v }))} columns={s.columns.map((c) => ({
            head: c.label, right: typeof s.rows[0][c.key] === "number", cell: ({ v }: { id: string; v: Record<string, unknown> }) => (c.key === "basis" ? <BasisTag value={v.basis as Basis} /> : <span className="inline-block max-w-md wrap-anywhere">{reportValue(v[c.key], "", c.key)}</span>),
          }))} /> : <p className="p-4 text-muted">Nothing in this period.</p>)}
          {s.truncated && <p className="border-t border-line p-4 text-muted">Only the first {num(s.rows.length)} of {num(s.total)} are listed.</p>}
        </Panel>))}
      <ul className="list-disc pl-5 text-muted">{d.limits.map((l) => <li key={l}>{l}</li>)}</ul>
    </div>
  );
}
