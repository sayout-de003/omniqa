import { type FormEvent, useState } from "react";
import { useNavigate } from "react-router";
import { ep } from "../api/endpoints";
import { useAction, useCan, useGet, useList } from "../api/hooks";
import type { CheckKey, Checks as Settings, DatabaseConnection, Environment, LoadApproval, LoadRequest, LoadSettings, TestAccount } from "../api/types";
import { Button, Check, Code, Confirm, Dialog, Empty, Facts, Failed, FormError, Load, Loading, Note, PageHeader, Panel, SelectField, Status, Tag, TextArea, TextField, TextLink, Time } from "../components/ui";
import { lines, num, words } from "../lib/format";
import { useProjectId } from "./project";

export function Checks() {
  const id = useProjectId();
  const can = useCan();
  const envs = useList<Environment>(ep.environments(id));
  const [chosen, setChosen] = useState("");
  const env = envs.items.find((e) => e.id === chosen) ?? envs.items[0];
  const q = useGet<Settings>(envs.isSuccess ? ep.checks(id) : null, { environment_id: env?.id });
  return (
    <>
      <PageHeader title="Checks" meta="Extra checks of the database, speed, code and packages." />
      {envs.error ? <Failed error={envs.error} retry={() => void envs.refetch()} /> : envs.isPending ? <Loading /> : !env ? <Panel><Empty title="No environment yet"><TextLink to={`/projects/${id}/connect`}>Connect an application</TextLink> first.</Empty></Panel> : (
        <div className="grid gap-4">
          <SelectField className="max-w-md" label="Environment" value={env.id} onChange={(e) => setChosen(e.target.value)}>{envs.items.map((e) => <option key={e.id} value={e.id}>{e.name}{e.is_production ? " (production)" : ""}</option>)}</SelectField>
          <Load q={q}>{(c) => <>
            <Choose projectId={id} env={env} settings={c} />
            <div className="grid gap-4 xl:grid-cols-2">
              <Database key={`d${env.id}`} env={env} />
              <Approval key={`a${env.id}`} env={env} load={c.load} />
              <LoadTest projectId={id} env={env} load={c.load} write={can("projects:write")} />
              <Sharing projectId={id} on={c.share_dependencies} />
            </div></>}</Load>
        </div>)}
    </>
  );
}

function Choose({ projectId, env, settings }: { projectId: string; env: Environment; settings: Settings }) {
  const can = useCan();
  const navigate = useNavigate();
  const [picked, setPicked] = useState<CheckKey[]>([]);
  const save = useAction({ done: "Saved" });
  const start = useAction<{ run_id: string }>({ quiet: true, onSuccess: (r) => navigate(`/projects/${projectId}/runs/${r.run_id}`) });
  const enabled = settings.checks.filter((c) => c.enabled).map((c) => c.key);
  const run = settings.checks.filter((c) => c.ready && picked.includes(c.key)).map((c) => c.key);
  const flip = (list: CheckKey[], k: CheckKey, on: boolean) => (on ? [...list, k] : list.filter((x) => x !== k));
  return (
    <Panel title="Checks" flush>
      <ul className="divide-y divide-line">{settings.checks.map((c) => (
        <li key={c.key} className="grid gap-x-6 gap-y-2 p-4 md:grid-cols-[minmax(0,1fr)_16rem]">
          <div><h3 className="font-medium">{c.name}</h3><p className="text-muted">{c.description}</p>
            <p className="mt-1"><Status value={c.ready ? "ready" : "blocked"} label={c.ready ? `Ready on ${env.name}` : "Not ready"} />{!c.ready && c.reason && <span>: {c.reason}</span>}</p></div>
          <div>
            {can("projects:write") && <Check label="Include in full and regression runs" aria-label={`Include in full and regression runs: ${c.name}`} checked={c.enabled} disabled={save.isPending} onChange={(e) => save.mutate({ method: "PATCH", path: ep.checks(projectId), body: { enabled: flip(enabled, c.key, e.target.checked) } })} />}
            {!can("projects:write") && c.enabled && <Tag>In full and regression runs</Tag>}
            {can("runs:execute") && <Check label="Run it now" aria-label={`Run it now: ${c.name}`} checked={!!c.ready && picked.includes(c.key)} disabled={!c.ready} onChange={(e) => setPicked(flip(picked, c.key, e.target.checked))} />}
          </div>
        </li>))}</ul>
      {can("runs:execute") && <div className="grid justify-items-start gap-3 border-t border-line p-4">
        {env.is_production && <p><strong>This is production.</strong> The run waits until someone with approval rights allows it.</p>}
        <FormError error={start.error} /><Button look="primary" busy={start.isPending} disabled={!run.length} onClick={() => start.mutate({ path: ep.checksRun(projectId), body: { environment_id: env.id, checks: run } })}>Start chosen checks</Button></div>}
    </Panel>
  );
}

// ------------------------------------------------------------------ database
function Database({ env }: { env: Environment }) {
  const can = useCan()("credentials:manage");
  const q = useGet<DatabaseConnection>(ep.database(env.id));
  const [open, setOpen] = useState(false);
  const save = useAction({ quiet: true, done: "Database connection stored", onSuccess: () => setOpen(false) });
  const remove = useAction({ done: "Database connection removed" });
  const none = q.error?.status === 404;
  const close = () => { setOpen(false); save.reset(); };
  const row = none ? undefined : q.data;
  return (
    <Panel title="Database connection" actions={can && (none || row) && <div className="flex gap-1"><Button onClick={() => setOpen(true)}>{row ? "Replace" : "Add"}</Button>{row && <Confirm look="quiet" label="Remove" title="Remove the database connection?" text="The stored connection string is deleted. Database checks stop." confirm="Remove connection" onConfirm={() => remove.mutate({ method: "DELETE", path: ep.database(env.id) })} />}</div>}>
      {none ? <p className="text-muted">No database is connected to {env.name}.</p> : <Load q={q} rows={2}>{(d) => <Facts items={[["Type", words(d.engine)], ["Connection string", "Stored, never shown"], ["Tables", d.tables.length ? d.tables.join(", ") : "All"], ["Rows examined", `At most ${num(d.row_limit)} per table and check`], ["Stored", <Time value={d.updated_at} />]]} />}</Load>}
      <Dialog title={`Database of ${env.name}`} open={open} onClose={close}>
        <form className="grid gap-4" autoComplete="off" onSubmit={(e) => { e.preventDefault(); const f = new FormData(e.currentTarget); save.mutate({ method: "PUT", path: ep.database(env.id), body: { url: f.get("url"), tables: lines(String(f.get("tables"))), row_limit: Number(f.get("row_limit")) } }); }}>
          <Note>Use a database account that can only read. OmniQA never writes, but such an account makes sure of it.</Note>
          <TextField label="Connection string" name="url" type="password" required maxLength={2000} autoComplete="off" hint="postgresql://user:password@host:5432/name, mysql://… or sqlite:////full/path. It is stored encrypted and never shown again." error={save.error?.fields.url} />
          <TextArea label="Tables (optional)" name="tables" mono defaultValue={row?.tables.join("\n")} hint="One per line. Empty means all." />
          <TextField label="Most rows to examine per table and check" name="row_limit" type="number" required min={1} max={5_000_000} defaultValue={row?.row_limit ?? 100_000} />
          <FormError error={save.error} /><Button type="submit" look="primary" busy={save.isPending}>Store connection</Button>
        </form>
      </Dialog>
    </Panel>
  );
}

// ------------------------------------------------------------------ load
function Approval({ env, load }: { env: Environment; load: LoadSettings }) {
  const can = useCan();
  const q = useGet<LoadApproval>(ep.loadApproval(env.id));
  const [open, setOpen] = useState(false);
  const [sure, setSure] = useState(false);
  const save = useAction({ quiet: true, done: "Load tests approved", onSuccess: () => close() });
  const stop = useAction({ done: "Load tests stopped. The approval has ended too." });
  const none = q.error?.status === 404;
  const close = () => { setOpen(false); setSure(false); save.reset(); };
  const row = none ? undefined : q.data;
  return (
    <Panel title="Approval for load tests" actions={can("runs:approve_sensitive") && (none || row) && env.base_url && <Button onClick={() => setOpen(true)}>{row ? "Change" : "Approve"}</Button>}>
      {none ? <p className="text-muted">Load tests are not approved for {env.name}, so none can run.</p> : <Load q={q} rows={2}>{(a) => <div className="grid gap-3">
        <Status value={a.valid ? "approved" : "blocked"} label={a.valid ? "Approved" : "Ended, because the address changed"} />
        <Facts items={[["Address", <Code>{a.base_url}</Code>], ["At most", `${num(a.max_users)} users, ${num(a.max_requests_per_second)} requests per second, ${num(a.max_seconds)} seconds`], ["Approved", <Time value={a.updated_at} />]]} />
        {can("runs:execute") && <div className="grid justify-items-start gap-1"><Button look="danger" busy={stop.isPending} onClick={() => stop.mutate({ method: "DELETE", path: ep.loadApproval(env.id) })}>Emergency stop</Button><p className="text-xs text-muted">Stops running load tests at once and ends this approval. There is no further question.</p></div>}</div>}</Load>}
      <Dialog title={`Approve load tests on ${env.name}`} open={open} onClose={close}>
        <form className="grid gap-4" onSubmit={(e: FormEvent<HTMLFormElement>) => { e.preventDefault(); const f = new FormData(e.currentTarget); save.mutate({ method: "PUT", path: ep.loadApproval(env.id), body: { max_users: Number(f.get("max_users")), max_requests_per_second: Number(f.get("max_rps")), max_seconds: Number(f.get("max_seconds")), authorization_confirmed: sure } }); }}>
          <p>A load test sends many requests to <Code>{env.base_url}</Code>. It can slow the application down or make it unavailable for its users.</p>
          <div className="grid gap-4 sm:grid-cols-3">
            <TextField label="Most users" name="max_users" type="number" required min={1} max={1000} defaultValue={row?.max_users ?? Math.max(10, load.users)} />
            <TextField label="Most requests per second" name="max_rps" type="number" required min={0.1} max={2000} step="any" defaultValue={row?.max_requests_per_second ?? 20} />
            <TextField label="Most seconds" name="max_seconds" type="number" required min={5} max={3600} defaultValue={row?.max_seconds ?? Math.max(60, load.seconds)} />
          </div>
          <Check required checked={sure} onChange={(e) => setSure(e.target.checked)} label="I may send this much traffic to this application, and its owner and its host agree." />
          <p className="text-muted">Your name is recorded.</p>
          <FormError error={save.error} /><Button type="submit" look="primary" busy={save.isPending} disabled={!sure}>Approve load tests</Button>
        </form>
      </Dialog>
    </Panel>
  );
}

const profiles: Record<string, string> = {
  smoke: "Smoke: a short test that it works at all", baseline: "Baseline: normal use, to compare with later", load: "Load: rise to the expected number of users", stress: "Stress: rise until it slows down",
  spike: "Spike: a sudden jump in users", soak: "Soak: steady use for a long time", recovery: "Recovery: does it get fast again after a peak",
};
const blank = (): LoadRequest => ({ method: "GET", path: "/", weight: 1 });
function LoadTest({ projectId, env, load, write }: { projectId: string; env: Environment; load: LoadSettings; write: boolean }) {
  const [open, setOpen] = useState(false);
  const t = load.thresholds;
  const limits = [t.p95_ms != null && `95% of requests within ${num(t.p95_ms)} ms`, t.error_rate != null && `at most ${num(t.error_rate * 100)}% failed`, t.min_rps != null && `at least ${num(t.min_rps)} requests per second`].filter(Boolean).join(", ");
  return (
    <Panel title="Load test" actions={write && <Button onClick={() => setOpen(true)}>Edit</Button>}>
      <Facts items={[["Type", profiles[load.profile] ?? words(load.profile)], ["Traffic", `Up to ${num(load.users)} users for ${num(load.seconds)} seconds`], ["Requests", <ul>{load.requests.map((r, i) => <li key={i}><Code>{r.method} {r.path}</Code></li>)}</ul>], ["Signed in as", load.role ?? "Nobody (guest)"], ["Fails when not", limits || "Nothing set, so it measures without judging"]]} />
      <Dialog title="Edit load test" open={open} onClose={() => setOpen(false)}><LoadForm projectId={projectId} env={env} load={load} done={() => setOpen(false)} /></Dialog>
    </Panel>
  );
}
function LoadForm({ projectId, env, load, done }: { projectId: string; env: Environment; load: LoadSettings; done: () => void }) {
  const accounts = useList<TestAccount>(ep.accounts(env.id));
  const [requests, setRequests] = useState(() => load.requests.map((r) => ({ ...r, body: r.json_body == null ? "" : JSON.stringify(r.json_body, null, 2) })));
  const [bad, setBad] = useState<number | null>(null);
  const save = useAction({ quiet: true, done: "Load test saved", onSuccess: done });
  const set = (i: number, v: Partial<(typeof requests)[number]>) => setRequests(requests.map((r, j) => (j === i ? { ...r, ...v } : r)));
  const optional = (v: FormDataEntryValue | null, by = 1) => (v ? Number(v) / by : null);
  const roles = [...new Set([...accounts.items.map((a) => a.role), ...(load.role ? [load.role] : [])])];
  const submit = (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    const f = new FormData(e.currentTarget);
    const out: LoadRequest[] = [];
    for (const [i, { body, ...r }] of requests.entries()) {
      try { out.push({ ...r, json_body: r.method !== "GET" && body.trim() ? JSON.parse(body) : null }); } catch { setBad(i); return; }
    }
    setBad(null);
    save.mutate({ method: "PATCH", path: ep.checks(projectId), body: { load: { profile: f.get("profile"), requests: out, role: f.get("role") || null, users: Number(f.get("users")), seconds: Number(f.get("seconds")), thresholds: { p95_ms: optional(f.get("p95")), error_rate: optional(f.get("errors"), 100), min_rps: optional(f.get("rps")) } } } });
  };
  return (
    <form className="grid gap-4" onSubmit={submit}>
      <SelectField label="Type" name="profile" defaultValue={load.profile}>{Object.entries(profiles).map(([k, l]) => <option key={k} value={k}>{l}</option>)}</SelectField>
      <div className="grid gap-4 sm:grid-cols-2">
        <TextField label="Users at the peak" name="users" type="number" required min={1} max={1000} defaultValue={load.users} /><TextField label="Seconds" name="seconds" type="number" required min={5} max={3600} defaultValue={load.seconds} />
      </div>
      <SelectField key={roles.length} label="Sign in as" name="role" defaultValue={load.role ?? ""}><option value="">Nobody (guest)</option>{roles.map((r) => <option key={r}>{r}</option>)}</SelectField>
      <fieldset className="grid gap-3"><legend className="mb-1 font-medium">Requests</legend>
        {requests.map((r, i) => (
          <div key={i} className="grid gap-2 border-l-2 border-line pl-3">
            <div className="grid gap-2 sm:grid-cols-[7rem_minmax(0,1fr)_6rem]">
              <SelectField label="Method" value={r.method} onChange={(e) => set(i, { method: e.target.value })}>{["GET", "POST", "PUT", "PATCH", "DELETE"].map((m) => <option key={m}>{m}</option>)}</SelectField>
              <TextField label="Path" required pattern="/([^\/\\].*)?" title="A path that starts with one slash, such as /products" maxLength={2000} value={r.path} onChange={(e) => set(i, { path: e.target.value })} />
              <TextField label="Share" type="number" required min={1} value={r.weight} onChange={(e) => set(i, { weight: Number(e.target.value) })} />
            </div>
            {r.method !== "GET" && <TextArea label="JSON body (optional)" mono value={r.body} onChange={(e) => set(i, { body: e.target.value })} hint="No real passwords or personal data." error={bad === i ? "This is not valid JSON." : null} />}
            {requests.length > 1 && <div><Button look="quiet" aria-label={`Remove request ${i + 1}`} onClick={() => setRequests(requests.filter((_, j) => j !== i))}>Remove</Button></div>}
          </div>))}
        <div><Button disabled={requests.length >= 20} onClick={() => setRequests([...requests, { ...blank(), body: "" }])}>Add request</Button></div>
        <p className="text-xs text-muted">Share: a request with 2 is sent twice as often as one with 1.</p></fieldset>
      <fieldset className="grid gap-4 sm:grid-cols-3"><legend className="mb-1 font-medium">Report a problem when</legend>
        <TextField label="95% take longer than (ms)" name="p95" type="number" min={1} max={600_000} step="any" defaultValue={load.thresholds.p95_ms ?? ""} />
        <TextField label="More fail than (%)" name="errors" type="number" min={0} max={100} step="any" defaultValue={load.thresholds.error_rate == null ? "" : Number((load.thresholds.error_rate * 100).toFixed(4))} />
        <TextField label="Requests per second stay below" name="rps" type="number" min={0.1} max={2000} step="any" defaultValue={load.thresholds.min_rps ?? ""} /></fieldset>
      {env.is_production && <p className="text-muted">Every load test on production waits for its own approval. A change here ends approvals that are open.</p>}
      <FormError error={save.error} /><Button type="submit" look="primary" busy={save.isPending}>Save load test</Button>
    </form>
  );
}

// ------------------------------------------------------------------ dependencies
function Sharing({ projectId, on }: { projectId: string; on: boolean }) {
  const can = useCan();
  const save = useAction({ done: "Saved" });
  const write = can("projects:write");
  const set = (v: boolean) => save.mutate({ method: "PATCH", path: ep.checks(projectId), body: { share_dependencies: v } });
  return (
    <Panel title="Sharing package names">
      <div className="grid justify-items-start gap-3">
        <p>To find vulnerable packages, OmniQA sends the names and versions of this project’s public packages to <strong>api.osv.dev</strong>, a service run by Google. Your source code is never sent.</p>
        <Status value={on ? "active" : "off"} label={on ? "Allowed" : "Not allowed, so packages are not checked"} />
        {on ? write && <Button busy={save.isPending} onClick={() => set(false)}>Stop sharing</Button>
          : write && can("security:manage") ? <Confirm look="plain" busy={save.isPending} label="Allow" title="Send package names to api.osv.dev?" confirm="Allow" text="Names and versions of this project’s public packages are sent there each time packages are checked." onConfirm={() => set(true)} />
            : <p className="text-muted">Only someone who may manage security can allow this.</p>}
      </div>
    </Panel>
  );
}
