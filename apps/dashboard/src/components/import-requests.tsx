import { type FormEvent, useState } from "react";
import { ep } from "../api/endpoints";
import { useAction } from "../api/hooks";
import type { ImportResult } from "../api/types";
import { bytes, plural } from "../lib/format";
import { chosenFile, keyValues } from "../lib/values";
import { Button, Dialog, Field, FormError, SelectField, TextArea, TextField, control } from "./ui";

const MOST = 15 * 1024 ** 2;

/** Requests from a Postman collection or a browser recording become draft scenarios. */
export function ImportRequests({ projectId }: { projectId: string }) {
  const [open, setOpen] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const a = useAction<ImportResult>({ quiet: true });
  const close = () => { setOpen(false); setProblem(null); a.reset(); };
  const submit = async (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    const f = new FormData(e.currentTarget);
    const file = chosenFile(e.currentTarget);
    if (!file) return;
    if (file.size > MOST) return setProblem(`The file is ${bytes(file.size)}. The most is ${bytes(MOST)}.`);
    let document: unknown;
    try { document = JSON.parse(await file.text()); } catch { /* handled below */ }
    if (!document || typeof document !== "object" || Array.isArray(document)) return setProblem("This file is not a Postman collection or a HAR recording. Both are JSON files.");
    let variables: Record<string, string>;
    try { variables = keyValues(String(f.get("variables"))); } catch (x) { return setProblem((x as Error).message); }
    setProblem(null);
    a.mutate({ path: ep.scenarioImport(projectId), body: { document, format: f.get("format"), role: f.get("role") || null, variables } });
  };
  return (
    <>
      <Button onClick={() => setOpen(true)}>Import requests</Button>
      <Dialog title="Import requests" open={open} onClose={close}>{a.data ? <Result r={a.data} done={close} /> : (
        <form className="grid gap-4" onSubmit={(e) => void submit(e)}>
          <p>Each request in the file becomes a draft scenario. Only requests to this project’s own hosts are imported. OmniQA does not store sign-in headers, cookies and keys from the file.</p>
          <Field label="File" error={problem} hint="A Postman collection (version 2) or a HAR recording from your browser.">{(p) => <input {...p} className={control} type="file" name="file" required accept=".json,.har,application/json" />}</Field>
          <SelectField label="Type" name="format"><option value="auto">Detect</option><option value="postman">Postman collection</option><option value="har">HAR recording</option></SelectField>
          <TextField label="Test account for requests that need a sign-in (optional)" name="role" maxLength={60} placeholder="customer" hint="The role of a stored test account." />
          <TextArea label="Postman variables (optional)" name="variables" mono hint="One name=value per line, such as baseUrl=https://staging.example.com. No passwords." />
          <FormError error={a.error} /><Button type="submit" look="primary" busy={a.isPending}>Import</Button>
        </form>)}</Dialog>
    </>
  );
}
function Result({ r, done }: { r: ImportResult; done: () => void }) {
  return (
    <div className="grid gap-4">
      <p role="status">{plural(r.scenario_ids.length, "draft scenario")} created.{r.unchanged > 0 && ` ${plural(r.unchanged, "request")} had a scenario already.`}</p>
      {r.skipped.length > 0 && <section><h3 className="font-medium">Not imported ({r.skipped.length})</h3><ul className="mt-1 grid max-h-72 gap-2 overflow-y-auto" tabIndex={0} aria-label="Requests that were not imported">{r.skipped.map((s, i) => <li key={i} className="wrap-anywhere">{s.name}<span className="block text-muted">{s.reason}</span></li>)}</ul></section>}
      <div><Button look="primary" onClick={done}>Done</Button></div>
    </div>
  );
}
