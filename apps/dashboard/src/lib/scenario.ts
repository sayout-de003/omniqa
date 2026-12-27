import type { Action, Assertion, ScenarioSpec, Step, Target } from "../api/types";

/** Form descriptions of packages/contracts/omniqa_contracts/scenario.py. The server validates again. */
export type FieldKind = "text" | "long" | "number" | "bool" | "numbers" | "json" | "map" | readonly string[];
export type FieldDef = { key: string; label: string; kind: FieldKind; required?: boolean; initial?: unknown };
type Def = { label: string; target?: "required" | "optional"; fields: FieldDef[] };

const METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"] as const;
const OPS = ["eq", "ne", "lt", "lte", "gt", "gte", "contains", "exists"] as const;
const value = (label = "Value"): FieldDef => ({ key: "value", label, kind: "text", required: true, initial: "" });
const op: FieldDef = { key: "op", label: "Comparison", kind: OPS, initial: "eq" };
const number = (label: string): FieldDef => ({ key: "number", label, kind: "number", required: true, initial: 0 });

export const ACTIONS: Record<string, Def> = {
  navigate: { label: "Open a page", fields: [{ key: "url", label: "Address or path", kind: "text", required: true, initial: "/" }] },
  click: { label: "Click", target: "required", fields: [{ key: "count", label: "Times", kind: "number", initial: 1 }] },
  // Empty is a real value here: clearing a field, or choosing the blank option.
  fill: { label: "Fill in", target: "required", fields: [{ ...value(), required: false }] },
  select: { label: "Choose an option", target: "required", fields: [{ ...value("Option"), required: false }] },
  set_checked: { label: "Check or uncheck", target: "required", fields: [{ key: "checked", label: "Checked", kind: "bool", initial: true }] },
  press: { label: "Press a key", target: "optional", fields: [{ key: "key", label: "Key", kind: "text", required: true, initial: "Enter" }] },
  upload: { label: "Upload a file", target: "required", fields: [{ key: "filename", label: "File name", kind: "text", required: true, initial: "file.txt" }, { key: "content", label: "Content", kind: "long", initial: "" }, { key: "mime_type", label: "File type", kind: "text", initial: "text/plain" }] },
  hover: { label: "Point at", target: "required", fields: [] },
  go_back: { label: "Go back", fields: [] },
  reload: { label: "Reload", fields: [] },
  wait_for: { label: "Wait", target: "optional", fields: [{ key: "milliseconds", label: "Milliseconds", kind: "number" }] },
  login: { label: "Sign in", fields: [{ key: "role", label: "Role (empty signs out)", kind: "text" }] },
  http_request: { label: "Send a request", fields: [
    { key: "method", label: "Method", kind: METHODS, initial: "GET" }, { key: "url", label: "Address or path", kind: "text", required: true, initial: "/" }, { key: "auth_role", label: "Sign in as role", kind: "text" },
    { key: "headers", label: "Headers", kind: "map" }, { key: "query", label: "Query", kind: "map" }, { key: "json_body", label: "JSON body", kind: "json" }, { key: "form_body", label: "Form body", kind: "map" }, { key: "raw_body", label: "Raw body", kind: "long" },
    { key: "repeat", label: "Times", kind: "number", initial: 1 }, { key: "concurrent", label: "All at the same time", kind: "bool", initial: false }] },
  extract: { label: "Remember a value", fields: [{ key: "var", label: "Name", kind: "text", required: true, initial: "value" }, { key: "source", label: "From", kind: ["json", "header", "text", "url"], initial: "json" }, { key: "expression", label: "Path, header or selector", kind: "text", initial: "" }] },
  launch_app: { label: "Start an application", fields: [{ key: "app", label: "Application", kind: "text", required: true, initial: "" }] },
};

export const ASSERTIONS: Record<string, Def> = {
  url_matches: { label: "Address matches", fields: [value("Regular expression")] },
  url_not_matches: { label: "Address does not match", fields: [value("Regular expression")] },
  text_visible: { label: "Text is visible", fields: [value("Text")] },
  text_absent: { label: "Text is not visible", fields: [value("Text")] },
  element_visible: { label: "Element is visible", target: "required", fields: [] },
  element_absent: { label: "Element is not there", target: "required", fields: [] },
  element_enabled: { label: "Element is enabled", target: "required", fields: [] },
  element_count: { label: "Number of elements", target: "required", fields: [op, number("Number")] },
  http_status: { label: "HTTP status", fields: [{ key: "one_of", label: "One of", kind: "numbers" }] },
  json_path: { label: "JSON value", fields: [{ key: "expression", label: "Path", kind: "text", required: true, initial: "" }, op, { key: "value", label: "Value (JSON)", kind: "json" }] },
  json_schema: { label: "JSON schema", fields: [{ key: "json_schema", label: "Schema", kind: "json", required: true, initial: {} }] },
  header_present: { label: "Header is present", fields: [value("Header")] },
  no_server_error: { label: "No server error", fields: [] },
  no_console_error: { label: "No browser error", fields: [] },
  state_changed: { label: "Something changed", fields: [] },
  field_invalid: { label: "Field is marked invalid", target: "required", fields: [] },
  same_status_all: { label: "All answers have one of these statuses", fields: [{ key: "one_of", label: "Statuses", kind: "numbers", required: true, initial: [200] }] },
  count_success: { label: "Number of successful answers", fields: [op, number("Number")] },
  response_time_ms: { label: "Response time in ms", fields: [{ ...op, initial: "lte" }, number("Milliseconds")] },
};

const emptyTarget = (): Target => ({ role: "button", name: "" });
function build(def: Def) {
  const out: Record<string, unknown> = {};
  for (const f of def.fields) if (f.initial !== undefined) out[f.key] = structuredClone(f.initial);
  if (def.target === "required") out.target = emptyTarget();
  return out;
}
export const newAction = (action: string): Action => ({ action, ...build(ACTIONS[action]) });
export const newAssertion = (kind: string): Assertion => ({ kind, oracle: "specified", severity_if_failed: "medium", ...build(ASSERTIONS[kind]) });
export const newStep = (): Step => ({ title: "", do: newAction("click"), assertions: [] });
export const newSpec = (): ScenarioSpec => ({
  key: `manual.${crypto.randomUUID().slice(0, 8)}`, title: "", objective: "", category: "functional", risk: "medium", priority: 3, adapter: "browser", user_role: null, mutates_state: false, destructive: false,
  steps: [{ title: "Open the page", do: newAction("navigate"), assertions: [newAssertion("no_server_error")] }],
});

const located = (t?: Target | null) => !!t && !!(t.role || t.test_id || t.label || t.css || t.text || t.x != null);

/** Problems a person can fix, before the server sees the scenario. */
export function problems(spec: ScenarioSpec): string[] {
  const out: string[] = [];
  if (!spec.title.trim()) out.push("Give the scenario a title.");
  if (!spec.steps.length) out.push("Add at least one step.");
  const check = (def: Def | undefined, v: Record<string, unknown>, where: string) => {
    if (!def) return void out.push(`${where}: this kind is not supported.`);
    if (def.target === "required" && !located(v.target as Target)) out.push(`${where}: say which element.`);
    for (const f of def.fields) if (f.required && (v[f.key] === "" || v[f.key] == null)) out.push(`${where}: fill in “${f.label}”.`);
  };
  const steps = (list: Step[], name: string) => list.forEach((s, i) => {
    if (!s.title.trim()) out.push(`${name} ${i + 1}: add a title.`);
    check(ACTIONS[s.do.action], s.do, `${name} ${i + 1}`);
    s.assertions?.forEach((a, j) => check(ASSERTIONS[a.kind], a, `${name} ${i + 1}, check ${j + 1}`));
  });
  steps(spec.steps, "Step");
  steps(spec.cleanup ?? [], "Cleanup step");
  return out;
}

export function describeTarget(t?: Target | null) {
  if (!t) return "";
  if (t.description) return t.description;
  if (t.role) return `${t.role}${t.name ? ` “${t.name}”` : ""}`;
  return t.label ?? t.text ?? t.test_id ?? t.css ?? (t.x != null ? `position ${t.x}, ${t.y}` : "");
}
