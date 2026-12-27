import { type FormEvent, useState } from "react";
import { useNavigate } from "react-router";
import { ep } from "../api/endpoints";
import { useAction, useCan, useList } from "../api/hooks";
import type { Environment, Repository, Run } from "../api/types";
import { Button, Dialog, FormError, SelectField, TextField } from "./ui";

export function StartRun({ projectId, scenarioIds, label = "Start a run" }: { projectId: string; scenarioIds?: string[]; label?: string }) {
  const [open, setOpen] = useState(false);
  if (!useCan()("runs:execute")) return null;
  return (
    <>
      <Button look={scenarioIds ? "plain" : "primary"} onClick={() => setOpen(true)}>{label}</Button>
      <Dialog title={label} open={open} onClose={() => setOpen(false)}><RunForm projectId={projectId} scenarioIds={scenarioIds} /></Dialog>
    </>
  );
}

function RunForm({ projectId, scenarioIds }: { projectId: string; scenarioIds?: string[] }) {
  const navigate = useNavigate();
  const envs = useList<Environment>(ep.environments(projectId));
  const repos = useList<Repository>(ep.repositories(projectId));
  const [env, setEnv] = useState("");
  // One key per opened form, so a double click cannot start two runs.
  const [key] = useState(() => crypto.randomUUID());
  const a = useAction<Run>({ quiet: true, onSuccess: (r) => navigate(`/projects/${projectId}/runs/${r.id}`) });
  const chosen = envs.items.find((e) => e.id === env) ?? envs.items[0];
  const submit = (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    const f = new FormData(e.currentTarget);
    a.mutate({ path: ep.runs(projectId), headers: { "Idempotency-Key": key }, body: {
      environment_id: f.get("environment_id"), kind: scenarioIds ? "targeted" : f.get("kind"), repository_id: f.get("repository_id") || null, branch: f.get("branch") || null,
      config: scenarioIds ? { scenario_ids: scenarioIds } : {},
    } });
  };
  if (envs.isSuccess && !envs.items.length) return <p>Connect an environment first, under Connections.</p>;
  return (
    <form onSubmit={submit} className="grid gap-4">
      <SelectField label="Environment" name="environment_id" value={chosen?.id ?? ""} onChange={(e) => setEnv(e.target.value)}>
        {envs.items.map((e) => <option key={e.id} value={e.id}>{e.name}{e.base_url && ` (${e.base_url})`}</option>)}
      </SelectField>
      {!scenarioIds && <SelectField label="What to do" name="kind">
        <option value="full">Full run: discover, plan, test and investigate</option>
        <option value="discovery">Discovery: map the application and draft scenarios</option>
        <option value="regression">Regression: run the approved scenarios again</option>
      </SelectField>}
      {repos.items.length > 0 && <>
        <SelectField label="Source code" name="repository_id" hint="Used to link failures to code."><option value="">Don’t use source code</option>{repos.items.map((r) => <option key={r.id} value={r.id}>{r.full_name}</option>)}</SelectField>
        <TextField label="Branch (optional)" name="branch" placeholder="Default branch" />
      </>}
      {chosen?.is_production && <p className="rounded-md border border-warn px-3 py-2"><strong>This is production.</strong> The run waits until someone with approval rights allows it.</p>}
      <FormError error={a.error ?? envs.error} />
      <Button type="submit" look="primary" busy={a.isPending} disabled={!chosen}>Start run</Button>
    </form>
  );
}
