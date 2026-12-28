import type { DatasetContent, DatasetKind } from "../api/types";

/** A field of a template or persona, as the form holds it. `kind` is a generator, or one of the fixed kinds. */
export type FieldRow = { name: string; kind: string; value: string; min: string; max: string; digits: string };
export const FIXED: Record<string, string> = { text: "Always this text", number: "Always this number", yes: "Always yes", no: "Always no", empty: "Always empty" };
export const GENERATORS: Record<string, string> = {
  first_name: "First name", last_name: "Last name", full_name: "Full name", email: "Email address", phone: "Phone number", company: "Company", street: "Street", city: "City", postcode: "Postcode", word: "Word", sentence: "Sentence", password: "Password",
  integer: "Whole number", decimal: "Decimal number", date: "Date", boolean: "Yes or no", uuid: "Unique id", choice: "One of a list", pattern: "Pattern", row: "Row number",
};
export const hasRange = (kind: string) => ["integer", "decimal", "date"].includes(kind);
export const newField = (): FieldRow => ({ name: "", kind: "full_name", value: "", min: "", max: "", digits: "2" });

export function toRows(fields: Record<string, unknown> | null | undefined): FieldRow[] {
  return Object.entries(fields ?? {}).map(([name, v]) => {
    const row = { ...newField(), name };
    if (typeof v === "string") return { ...row, kind: "text", value: v };
    if (typeof v === "number") return { ...row, kind: "number", value: String(v) };
    if (typeof v === "boolean") return { ...row, kind: v ? "yes" : "no" };
    if (v === null || typeof v !== "object") return { ...row, kind: "empty" };
    const g = (v as { generate: { kind: string; min?: number | null; max?: number | null; digits?: number; options?: unknown[]; pattern?: string } }).generate;
    return { ...row, kind: g.kind, value: g.kind === "choice" ? (g.options ?? []).join("\n") : g.pattern ?? "", min: g.min == null ? "" : String(g.min), max: g.max == null ? "" : String(g.max), digits: String(g.digits ?? 2) };
  });
}
export function toFields(rows: FieldRow[]): Record<string, unknown> {
  const names = rows.map((r) => r.name.trim());
  const twice = names.find((n, i) => names.indexOf(n) !== i);
  if (twice !== undefined) throw new Error(twice ? `The field “${twice}” is there twice.` : "Give every field a name.");
  return Object.fromEntries(rows.map((r) => {
    const range = { ...(r.min !== "" && { min: Number(r.min) }), ...(r.max !== "" && { max: Number(r.max) }) };
    const fixed: Record<string, unknown> = { text: r.value, number: Number(r.value), yes: true, no: false, empty: null };
    if (r.kind in fixed) return [r.name.trim(), fixed[r.kind]];
    return [r.name.trim(), { generate: {
      kind: r.kind, ...(hasRange(r.kind) && range), ...(r.kind === "decimal" && { digits: Number(r.digits) }), ...(r.kind === "pattern" && { pattern: r.value }),
      ...(r.kind === "choice" && { options: r.value.split("\n").map((x) => x.trim()).filter(Boolean) }),
    } }];
  }));
}

export const KINDS: Record<DatasetKind, { label: string; text: string }> = {
  dataset: { label: "Fixed rows", text: "Values that you write down, such as product numbers that exist." },
  template: { label: "Template", text: "Made-up rows of the same shape, such as ten customers." },
  persona: { label: "Persona", text: "One made-up person for a role." },
  setup: { label: "Setup steps", text: "Steps that prepare data before a scenario." },
  teardown: { label: "Cleanup steps", text: "Steps that remove data after a scenario." },
};
export const hasSteps = (kind: DatasetKind) => kind === "setup" || kind === "teardown";
/** How a scenario refers to the values. */
export const reference = (kind: DatasetKind, name: string, field = "FIELD") => (kind === "persona" ? `{{data.persona.${field}}}` : `{{data.${name || "NAME"}.${field}}}`);
export const emptyContent = (kind: DatasetKind): DatasetContent => (kind === "dataset" ? { rows: [{ name: "example" }] } : hasSteps(kind) ? { steps: [] } : { fields: { full_name: { generate: { kind: "full_name" } }, email: { generate: { kind: "email" } } }, count: 1 });
