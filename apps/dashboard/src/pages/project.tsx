import { type FormEvent, useState } from "react";
import { useNavigate, useParams, useSearchParams } from "react-router";
import { ep } from "../api/endpoints";
import { useAction, useCan, useGet, useList } from "../api/hooks";
import type { Environment, Finding, GatePolicy, Project, ProjectOverviewData, Question, Run, Schedule, TrendPoint, Workspace } from "../api/types";
import { AskClaude } from "../components/ask-claude";
import { Outcomes } from "../components/outcomes";
import { StartRun } from "../components/start-run";
import { Button, ButtonLink, Check, Code, Confirm, ConfidenceTag, Dialog, Empty, FormError, ListTable, Load, PageHeader, Panel, SelectField, SeverityTag, Stat, Stats, Status, Table, Tag, TextArea, TextField, TextLink, Time } from "../components/ui";
import { lines, num, words } from "../lib/format";

export const useProjectId = () => useParams().projectId!;

export function Projects() {
  const can = useCan();
  const [params, setParams] = useSearchParams();
  const q = useList<Project>(ep.projects);
  const close = () => setParams({}, { replace: true });
  const add = can("projects:write") && <Button look="primary" onClick={() => setParams({ new: "1" })}>New project</Button>;
  return (
    <>
      <PageHeader title="Projects" actions={add} />
      <Panel flush>
        <ListTable q={q} label="Projects" empty={<Empty title="No projects yet" action={add}>A project is one product: its web address, code and test accounts.</Empty>} columns={[
          { head: "Project", wide: true, cell: (p) => <><TextLink to={`/projects/${p.id}`}>{p.name}</TextLink>{p.description && <p className="text-muted">{p.description}</p>}</> },
          { head: "State", cell: (p) => (p.archived_at ? <Tag>Archived</Tag> : <Status value={p.state} />) },
          { head: "Autonomy", cell: (p) => words(p.autonomy) },
          { head: "Changed", cell: (p) => <Time value={p.updated_at} /> },
        ]} />
      </Panel>
      <Dialog title="New project" open={params.has("new") && can("projects:write")} onClose={close}><NewProject /></Dialog>
    </>
  );
}

function NewProject() {
  const navigate = useNavigate();
  const ws = useList<Workspace>(ep.workspaces);
  const a = useAction<Project>({ quiet: true, onSuccess: (p) => navigate(`/projects/${p.id}/connect`) });
  const submit = (e: FormEvent<HTMLFormElement>) => { e.preventDefault(); a.mutate({ path: ep.projects, body: Object.fromEntries(new FormData(e.currentTarget)) }); };
  return (
    <form onSubmit={submit} className="grid gap-4">
      <TextField label="Name" name="name" required maxLength={120} error={a.error?.fields.name} />
      <TextArea label="Description (optional)" name="description" />
      {ws.items.length > 1 ? <SelectField label="Workspace" name="workspace_id">{ws.items.map((w) => <option key={w.id} value={w.id}>{w.name}</option>)}</SelectField>
        : ws.items[0] && <input type="hidden" name="workspace_id" value={ws.items[0].id} />}
      <FormError error={a.error ?? ws.error} />
      <Button type="submit" look="primary" busy={a.isPending} disabled={!ws.items.length}>Create project</Button>
    </form>
  );
}

const total = (v: Record<string, number | undefined>) => Object.values(v).reduce<number>((n, x) => n + (x ?? 0), 0);
const parts = (v: Record<string, number | undefined>) => Object.entries(v).filter(([, n]) => n).map(([k, n]) => `${num(n)} ${words(k).toLowerCase()}`).join(", ");

export function ProjectOverview() {
  const id = useProjectId();
  const can = useCan();
  const base = `/projects/${id}`;
  const project = useGet<Project>(ep.project(id));
  const q = useGet<ProjectOverviewData>(ep.overview(id), undefined, { every: 15_000 });
  const trends = useGet<TrendPoint[]>(can("reports:read") ? ep.trends(id) : null);
  const runs = useList<Run>(ep.runs(id), { limit: 5 }, { every: 15_000 });
  const findings = useList<Finding>(ep.findings(id), { status: "open", limit: 8 });
  const questions = useList<Question>(ep.questions(id), { status: "open" });
  const p = project.data;
  return (
    <>
      <PageHeader title={p?.name ?? "Project"} meta={p && <><Status value={p.state} /><span>Autonomy: {words(p.autonomy)}</span></>} actions={!!q.data?.environments.length && <><AskClaude question={`Use OmniQA. Test the project "${p?.name ?? id}" (${id}) like a senior tester. Call testing_guide first and follow it from start to end.`} /><StartRun projectId={id} /></>} />
      {questions.items.length > 0 && <p className="mb-4"><TextLink to="knowledge">{questions.items.length === 1 ? "A question waits" : `${num(questions.items.length)}${questions.hasNextPage ? " or more" : ""} questions wait`} for your answer</TextLink></p>}
      <Load q={q}>{(o) => !o.environments.length ? (
        <Panel><Empty title="Connect something to test" action={<ButtonLink look="primary" to="connect">Connect an application</ButtonLink>}>Start with a web address. You can add source code and test accounts afterwards.</Empty></Panel>
      ) : (
        <>
          <Stats>
            <Stat label="Features found" to="discovery" value={num(total(o.features_by_status))} note={parts(o.features_by_status) || undefined} />
            <Stat label="Without a scenario" to="discovery" value={num(o.features_without_scenarios)} note="Features nothing tests yet." />
            <Stat label="Scenarios" to="scenarios" value={num(total(o.scenarios_by_state))} note={parts(o.scenarios_by_state) || undefined} />
            <Stat label="Open findings" to="findings" value={num(total(o.open_findings_by_severity))} note={`${num(o.confirmed_open_findings)} confirmed as bugs`} />
          </Stats>
          <div className="grid gap-4 xl:grid-cols-[minmax(0,2fr)_minmax(0,1fr)]">
            <div className="grid content-start gap-4">
              {can("reports:read") && <Panel title="Scenario outcomes by run" flush><Load q={trends}>{(t) => <Outcomes runs={t} base={base} />}</Load></Panel>}
              <Panel title="Open findings" flush actions={<TextLink to="findings">All findings</TextLink>}>
                <ListTable q={{ ...findings, hasNextPage: false }} label="Open findings" empty={<Empty title="No open findings">This only covers what has been tested so far. See coverage under Discovery.</Empty>} columns={[
                  { head: "Finding", wide: true, cell: (f) => <TextLink to={`findings/${f.id}`}>{f.title}</TextLink> },
                  { head: "Severity", cell: (f) => <SeverityTag value={f.severity} /> },
                  { head: "Confidence", cell: (f) => <ConfidenceTag value={f.confidence} /> },
                ]} />
              </Panel>
            </div>
            <div className="grid content-start gap-4">
              <Panel title="Latest runs" flush actions={<TextLink to="runs">All runs</TextLink>}><ListTable q={{ ...runs, hasNextPage: false }} label="Latest runs" empty={<Empty title="No runs yet" />} columns={[
                { head: "Run", cell: (r) => <TextLink to={`runs/${r.id}`}>{words(r.kind)}</TextLink> }, { head: "Status", cell: (r) => <Status value={r.status} /> }, { head: "Started", cell: (r) => <Time value={r.created_at} /> }]} /></Panel>
              <Panel title="Connections" flush actions={<TextLink to="connect">Manage</TextLink>}><Table label="Connections" rows={[...o.environments, ...o.repositories]} columns={[
                { head: "Name", wide: true, cell: (c) => c.name }, { head: "State", cell: (c) => <Status value={c.state} /> }]} /></Panel>
              {o.recent_commits.length > 0 && <Panel title="Analyzed commits" flush><Table label="Analyzed commits" rows={o.recent_commits.map((c) => ({ ...c, id: c.repository_id + c.created_at }))} columns={[
                { head: "Commit", cell: (c) => <Code>{c.commit_sha?.slice(0, 10) ?? "–"}</Code> }, { head: "Branch", cell: (c) => <Code>{c.branch ?? "–"}</Code> }, { head: "Analyzed", cell: (c) => <Time value={c.created_at} /> }]} /></Panel>}
            </div>
          </div>
        </>
      )}</Load>
    </>
  );
}

const budgets: [string, string][] = [
  ["timeout_seconds", "Seconds per job"], ["max_actions", "Actions per exploration"], ["max_depth", "Exploration depth"], ["max_states", "Page states per exploration"],
];

export function ProjectSettings() {
  const id = useProjectId();
  const can = useCan();
  const navigate = useNavigate();
  const q = useGet<Project>(ep.project(id));
  const save = useAction({ done: "Settings saved", quiet: true });
  const remove = useAction({ done: "Project deleted", onSuccess: () => navigate("/projects") });
  const submit = (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    const f = new FormData(e.currentTarget);
    save.mutate({
      method: "PATCH", path: ep.project(id), body: {
        name: f.get("name"), description: f.get("description"), autonomy: f.get("autonomy"), exclude_patterns: lines(String(f.get("exclude"))),
        budgets: { ...q.data!.budgets, ...Object.fromEntries(budgets.filter(([k]) => f.get(k)).map(([k]) => [k, Number(f.get(k))])) },
      },
    });
  };
  return (
    <>
      <PageHeader title="Project settings" />
      <Load q={q}>{(p) => (
        <form onSubmit={submit} className="grid max-w-3xl gap-4">
          <Panel title="General"><div className="grid gap-4">
            <TextField label="Name" name="name" defaultValue={p.name} required maxLength={120} />
            <TextArea label="Description" name="description" defaultValue={p.description} />
            <SelectField label="Autonomy" name="autonomy" defaultValue={p.autonomy} hint="Each environment can restrict this further.">
              <option value="observe">Observe: look only, never change data</option>
              <option value="test">Test: fill in forms and change test data</option>
              <option value="repair">Repair: also propose fixes on a separate branch</option>
            </SelectField>
          </div></Panel>
          <Panel title="Limits"><div className="grid gap-4 sm:grid-cols-2">
            {budgets.map(([k, l]) => <TextField key={k} label={l} name={k} type="number" min={1} defaultValue={p.budgets[k]} placeholder="Default" />)}
            <TextArea className="sm:col-span-2" label="Never open these addresses" name="exclude" mono defaultValue={p.exclude_patterns.join("\n")} hint="One pattern per line." />
          </div></Panel>
          <FormError error={save.error} />
          {can("projects:write") && <div><Button type="submit" look="primary" busy={save.isPending}>Save settings</Button></div>}
        </form>
      )}</Load>
      <div className="mt-6 grid max-w-3xl gap-4">
        <QualityGate projectId={id} />
        <Schedules projectId={id} />
        {can("projects:delete") && <Panel title="Delete project"><p className="mb-3">This deletes its scenarios, runs, findings and evidence.</p>
          <Confirm label="Delete project" title="Delete this project?" confirm="Delete project" busy={remove.isPending} text="Scenarios, runs, findings and evidence are deleted. You cannot undo this." onConfirm={() => remove.mutate({ method: "DELETE", path: ep.project(id) })} /></Panel>}
      </div>
    </>
  );
}

const rules: [keyof GatePolicy, string][] = [
  ["critical_scenarios_pass", "All critical scenarios pass"], ["no_open_critical_findings", "No open critical findings"], ["no_new_high_security_findings", "No new high-severity security findings"],
  ["api_contract_tests_pass", "API tests pass"], ["no_regressions", "Nothing that passed before fails now"], ["require_complete_run", "Every planned step finished"],
];
function QualityGate({ projectId }: { projectId: string }) {
  const can = useCan()("environments:manage");
  const q = useGet<GatePolicy>(ep.qualityGate(projectId));
  const envs = useList<Environment>(ep.environments(projectId));
  const save = useAction({ quiet: true, done: "Quality gate saved" });
  const [pulls, setPulls] = useState<boolean | null>(null);
  const optional = (v: FormDataEntryValue | null) => (v ? Number(v) : null);
  return (
    <Panel title="Quality gate"><Load q={q}>{(g) => (
      <form className="grid gap-4" onSubmit={(e) => {
        e.preventDefault();
        const f = new FormData(e.currentTarget);
        save.mutate({ method: "PUT", path: ep.qualityGate(projectId), body: { ...Object.fromEntries(rules.map(([k]) => [k, f.has(k)])), max_open_high_findings: optional(f.get("max")), min_feature_coverage_percent: optional(f.get("min")), environment_id: f.get("environment_id") || null, triggers: { pull_request: f.has("pull_request"), fork_pull_request: f.has("fork_pull_request"), commit: f.has("commit"), deployment: f.has("deployment") } } });
      }}>
        <p className="text-muted">A run fails its check on GitHub, GitLab or Bitbucket when a selected rule is not met.</p>
        <div>{rules.map(([k, l]) => <Check key={k} name={k} label={l} defaultChecked={Boolean(g[k])} />)}</div>
        <div className="grid gap-4 sm:grid-cols-2">
          <TextField label="Most open high-severity findings" name="max" type="number" min={0} defaultValue={g.max_open_high_findings ?? ""} placeholder="No limit" />
          <TextField label="Least features exercised, in percent" name="min" type="number" min={0} max={100} defaultValue={g.min_feature_coverage_percent ?? ""} placeholder="No limit" />
          <SelectField key={envs.items.length} label="Environment for these runs" name="environment_id" defaultValue={g.environment_id ?? ""}><option value="">Not chosen</option>{envs.items.map((e) => <option key={e.id} value={e.id}>{e.name}</option>)}</SelectField>
        </div>
        <fieldset><legend className="font-medium">Start a run</legend>
          <Check name="pull_request" label="For pull requests and merge requests" checked={pulls ?? g.triggers.pull_request} onChange={(e) => setPulls(e.target.checked)} />
          <Check name="fork_pull_request" label="Also for pull requests from forks" defaultChecked={g.triggers.fork_pull_request} disabled={!(pulls ?? g.triggers.pull_request)} hint="Anyone can open one, so each run waits until a person approves it. It gets no test accounts, and OmniQA never fetches the fork’s code." />
          <Check name="commit" label="For pushed commits" defaultChecked={g.triggers.commit} />
          <Check name="deployment" label="After a deployment" defaultChecked={g.triggers.deployment} hint="When your code host reports one for an environment with the same name or address." /></fieldset>
        <FormError error={save.error} />
        {can && <div><Button type="submit" look="primary" busy={save.isPending}>Save quality gate</Button></div>}
      </form>)}</Load></Panel>
  );
}

function Schedules({ projectId }: { projectId: string }) {
  const can = useCan()("runs:execute");
  const [open, setOpen] = useState(false);
  const q = useList<Schedule>(ep.schedules(projectId));
  const envs = useList<Environment>(ep.environments(projectId));
  const add = useAction({ done: "Schedule added", quiet: true, onSuccess: () => setOpen(false) });
  const change = useAction();
  return (
    <Panel title="Scheduled runs" flush actions={can && <Button onClick={() => setOpen(true)} disabled={!envs.items.length}>Add schedule</Button>}>
      <ListTable q={q} label="Scheduled runs" empty={<Empty title="No scheduled runs" />} columns={[
        { head: "Name", wide: true, cell: (s) => s.name }, { head: "Cron (UTC)", cell: (s) => <Code>{s.cron}</Code> },
        { head: "State", cell: (s) => <Status value={s.enabled ? "active" : "off"} /> },
        { head: "Actions", cell: (s) => can && <div className="flex gap-1">
          <Button look="quiet" onClick={() => change.mutate({ method: "PATCH", path: ep.schedule(s.id), body: { enabled: !s.enabled } })}>{s.enabled ? "Turn off" : "Turn on"}</Button>
          <Confirm look="quiet" label="Delete" title={`Delete “${s.name}”?`} text="Runs it already started are kept." confirm="Delete schedule" onConfirm={() => change.mutate({ method: "DELETE", path: ep.schedule(s.id) })} /></div> },
      ]} />
      <Dialog title="Add schedule" open={open} onClose={() => setOpen(false)}>
        <form className="grid gap-4" onSubmit={(e) => { e.preventDefault(); add.mutate({ path: ep.schedules(projectId), body: Object.fromEntries(new FormData(e.currentTarget)) }); }}>
          <TextField label="Name" name="name" required />
          <SelectField label="Environment" name="environment_id">{envs.items.map((e) => <option key={e.id} value={e.id}>{e.name}</option>)}</SelectField>
          <TextField label="Cron expression" name="cron" required defaultValue="0 2 * * *" hint="Five fields, in UTC. 0 2 * * * runs every day at 02:00." error={add.error?.fields.cron} />
          <FormError error={add.error} /><Button type="submit" look="primary" busy={add.isPending}>Add schedule</Button>
        </form>
      </Dialog>
    </Panel>
  );
}
