import { type FormEvent, useState } from "react";
import { useNavigate } from "react-router";
import { ep } from "../api/endpoints";
import { useAction, useCan, useGet, useList } from "../api/hooks";
import type { Environment, Estimate, Feature, Repository, Run } from "../api/types";
import { amount, inr, lines, meterName } from "../lib/format";
import { Button, Check, Dialog, FormError, Load, SelectField, TextArea, TextField } from "./ui";

type Kind = "full" | "discovery" | "regression";
export function StartRun({ projectId, scenarioIds, label = "Start a run", kind, look }: { projectId: string; scenarioIds?: string[]; label?: string; kind?: Kind; look?: "primary" | "plain" }) {
  const [open, setOpen] = useState(false);
  if (!useCan()("runs:execute")) return null;
  return (
    <>
      <Button look={look ?? (scenarioIds ? "plain" : "primary")} onClick={() => setOpen(true)}>{label}</Button>
      <Dialog title={label} open={open} onClose={() => setOpen(false)}><RunForm projectId={projectId} scenarioIds={scenarioIds} first={kind ?? "full"} /></Dialog>
    </>
  );
}

const modes: Record<string, string> = {
  autonomous: "Everything it can reach", guided: "Only from addresses that I give", targeted: "Chosen features or addresses", risk: "Riskiest pages first", regression: "Pages that had problems before first", post_deploy: "New pages, and pages that a change affects, first",
};
const FORM_LIMIT = 50;

/** The `config` of a run, from the form. Only what a person chose is sent. */
export function runConfig(f: FormData, explores: boolean, scenarioIds?: string[]) {
  const browsers = f.getAll("browser");
  const mode = String(f.get("mode") ?? "autonomous");
  const themes = f.getAll("theme"), components = lines(String(f.get("components") ?? ""));
  return {
    ...(scenarioIds && { scenario_ids: scenarioIds }),
    ...(explores && mode !== "autonomous" && {
      exploration_mode: mode,
      ...((mode === "guided" || mode === "targeted") && { focus_urls: lines(String(f.get("urls") ?? "")) }),
      ...(mode === "targeted" && { focus_features: f.getAll("feature") }),
    }),
    ...((themes.length > 0 || components.length > 0 || f.has("reduced")) && { visual: { themes: ["light", ...themes], components, reduced_motion: f.has("reduced") } }),
    ...(browsers.length > 0 && { compatibility: { browsers, max_scenarios: Number(f.get("most")) || 20 } }),
  };
}

function RunForm({ projectId, scenarioIds, first }: { projectId: string; scenarioIds?: string[]; first: Kind }) {
  const navigate = useNavigate();
  const envs = useList<Environment>(ep.environments(projectId));
  const repos = useList<Repository>(ep.repositories(projectId));
  const [env, setEnv] = useState("");
  const [kind, setKind] = useState<string>(first);
  const [mode, setMode] = useState("autonomous");
  const [browsers, setBrowsers] = useState<string[]>([]);
  // One key per opened form, so a double click cannot start two runs.
  const [key] = useState(() => crypto.randomUUID());
  const a = useAction<Run>({ quiet: true, onSuccess: (r) => navigate(`/projects/${projectId}/runs/${r.id}`) });
  const chosen = envs.items.find((e) => e.id === env) ?? envs.items[0];
  const explores = !scenarioIds && (kind === "full" || kind === "discovery");
  const tests = !!scenarioIds || kind !== "discovery";
  const submit = (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    const f = new FormData(e.currentTarget);
    a.mutate({ path: ep.runs(projectId), headers: { "Idempotency-Key": key }, body: {
      environment_id: f.get("environment_id"), kind: scenarioIds ? "targeted" : kind, repository_id: f.get("repository_id") || null, branch: f.get("branch") || null,
      config: runConfig(f, explores, scenarioIds),
    } });
  };
  if (envs.isSuccess && !envs.items.length) return <p>Connect an environment first, under Connections.</p>;
  return (
    <form onSubmit={submit} className="grid gap-4">
      <SelectField label="Environment" name="environment_id" value={chosen?.id ?? ""} onChange={(e) => setEnv(e.target.value)}>
        {envs.items.map((e) => <option key={e.id} value={e.id}>{e.name}{e.base_url && ` (${e.base_url})`}</option>)}
      </SelectField>
      {!scenarioIds && <SelectField label="What to do" value={kind} onChange={(e) => setKind(e.target.value)}>
        <option value="full">Full run: discover, plan, test and investigate</option>
        <option value="discovery">Discovery: map the application and draft scenarios</option>
        <option value="regression">Regression: run the approved scenarios again</option>
      </SelectField>}
      {explores && <SelectField label="What to explore" name="mode" value={mode} onChange={(e) => setMode(e.target.value)}>{Object.entries(modes).map(([k, l]) => <option key={k} value={k}>{l}</option>)}</SelectField>}
      {explores && mode === "targeted" && <FeatureChoice projectId={projectId} />}
      {explores && (mode === "guided" || mode === "targeted") && <TextArea label={mode === "guided" ? "Addresses" : "Addresses (optional)"} name="urls" mono required={mode === "guided"} placeholder="/checkout" hint={`One path or address per line, at most ${FORM_LIMIT}. Only on this environment’s hosts.`} />}
      {repos.items.length > 0 && <>
        <SelectField label="Source code" name="repository_id" hint="Used to link failures to code."><option value="">Don’t use source code</option>{repos.items.map((r) => <option key={r.id} value={r.id}>{r.full_name}</option>)}</SelectField>
        <TextField label="Branch (optional)" name="branch" placeholder="Default branch" />
      </>}
      {tests && <details><summary className="cursor-pointer font-medium">Other browsers and pictures</summary><div className="mt-3 grid gap-4">
        <fieldset><legend className="font-medium">Repeat browser scenarios in</legend>
          {[["firefox", "Firefox"], ["webkit", "WebKit, the engine of Safari"]].map(([k, l]) => <Check key={k} name="browser" value={k} label={l} checked={browsers.includes(k)} onChange={(e) => setBrowsers(e.target.checked ? [...browsers, k] : browsers.filter((x) => x !== k))} />)}</fieldset>
        {browsers.length > 0 && <TextField label="At most this many scenarios" name="most" type="number" min={1} max={200} defaultValue={20} hint="The most important ones are taken." />}
        {!scenarioIds && <fieldset className="grid gap-1"><legend className="font-medium">Compare pictures also</legend>
          <Check name="theme" value="dark" label="In the dark theme" /><Check name="reduced" label="With less motion" />
          <TextArea label="Of single components (optional)" name="components" mono hint="One CSS selector per line, at most 20." /></fieldset>}
      </div></details>}
      {chosen?.is_production && <p className="rounded-md border border-warn px-3 py-2"><strong>This is production.</strong> The run waits until someone with approval rights allows it.</p>}
      <CostEstimate projectId={projectId} kind={scenarioIds ? "targeted" : kind} />
      <FormError error={a.error ?? envs.error} />
      <Button type="submit" look="primary" busy={a.isPending} disabled={!chosen}>Start run</Button>
    </form>
  );
}

function FeatureChoice({ projectId }: { projectId: string }) {
  const q = useList<Feature>(ep.features(projectId), { limit: 200 });
  return (
    <Load q={{ ...q, data: q.isSuccess ? q.items.filter((f) => f.review !== "excluded") : undefined }} rows={2}>{(all) => all.length ? (
      <fieldset><legend className="font-medium">Features</legend><div className="max-h-48 overflow-y-auto rounded-md border border-line px-3 py-1">{all.map((f) => <Check key={f.id} name="feature" value={f.id} label={f.name} />)}</div>{q.hasNextPage && <Button look="quiet" busy={q.isFetchingNextPage} onClick={() => void q.fetchNextPage()}>Load more</Button>}</fieldset>
    ) : <p className="text-muted">No features are known yet. Give addresses instead.</p>}</Load>
  );
}

/** An estimate, and always shown as one: from past runs, or the most that the time limits allow. */
export function CostEstimate({ projectId, kind }: { projectId: string; kind: string }) {
  const q = useGet<Estimate>(ep.estimate(projectId), { kind });
  return (
    <section aria-label="Estimate" className="rounded-md bg-raised p-3">
      <Load q={q} rows={2}>{(e) => <div className="grid gap-1">
        <p className="font-medium">{e.typical_cost_inr === null ? `Estimate: at most ${inr(e.high_cost_inr * 100)} extra` : `Estimate: usually ${inr(e.typical_cost_inr * 100)} extra, at most ${inr(e.high_cost_inr * 100)} so far`}</p>
        <p className="text-xs text-muted">{e.explanation} Extra means beyond what your plan includes, before tax.</p>
        {e.meters.length > 0 && <details><summary className="cursor-pointer text-xs">Expected use</summary><ul className="mt-1 text-xs">{e.meters.map((m) => <li key={m.meter}>{meterName(m.meter)}: {m.typical === null ? `at most ${amount(m.meter, m.high)}` : `usually ${amount(m.meter, m.typical)}, at most ${amount(m.meter, m.high)} so far`}{m.remaining !== null && `. Left this month: ${amount(m.meter, m.remaining)}`}</li>)}</ul></details>}
        {e.exceeded.length > 0 && <p className="text-bad">Too little is left this month for {e.exceeded.map((m) => meterName(m).toLowerCase()).join(", ")}, so this run would be refused.</p>}
      </div>}</Load>
    </section>
  );
}
