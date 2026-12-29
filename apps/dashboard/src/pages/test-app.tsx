import { type DragEvent, type FormEvent, useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router";
import { request, send } from "../api/client";
import { ep } from "../api/endpoints";
import { useCan, useList } from "../api/hooks";
import type { Agent, Application, Environment, MobileBuild, Ownership, Project, Run, Workspace } from "../api/types";
import { OwnershipView } from "../components/ownership";
import { Button, ButtonLink, Check, Code, control, Field, Note, PageHeader, Panel, SelectField, TextArea, TextField } from "../components/ui";
import { connected, ready } from "../lib/computer";
import { bridge, type DroppedApp, useDesktop } from "../lib/desktop";
import { bytes } from "../lib/format";

const MOST = 200 * 1024 ** 2;
type Phone = { file: File; name: string; platform: "android" | "ios" };
const DOMAIN = /^(localhost|\[[0-9a-f:]+\]|[a-z0-9-]+(\.[a-z0-9-]+)+)(:\d+)?([/?#].*)?$/i;
const PRIVATE = /^(localhost|.*\.localhost|127\..*|10\..*|192\.168\..*|172\.(1[6-9]|2\d|3[01])\..*|\[.*\]|[^.]+|.*\.(local|internal|test))$/i;

/** People paste addresses without https://. A computer of one's own is rarely reached with it. */
export function address(typed: string): string {
  const text = typed.trim();
  if (!DOMAIN.test(text)) return text;
  const host = text.replace(/^(\[[^\]]*\]|[^:/?#]*).*$/, "$1");
  return `${PRIVATE.test(host) ? "http" : "https"}://${text}`;
}
export function isPrivate(url: string): boolean {
  try { return PRIVATE.test(new URL(url).hostname); } catch { return false; }
}

/** What was made so far. A second try goes on from there, so that nothing is made twice. */
type Made = { project?: Project; application?: Application; build?: MobileBuild; environment?: Environment; account?: boolean; code?: boolean; key: string };

export function TestApp() {
  const navigate = useNavigate();
  const can = useCan();
  const computer = useDesktop();
  const door = bridge();
  const spaces = useList<Workspace>(ep.workspaces);
  const agents = useList<Agent>(door ? null : ep.agents, { limit: 200 });
  const [name, setName] = useState("");
  const [url, setUrl] = useState("");
  const [program, setProgram] = useState<DroppedApp | null>(null);
  const [phone, setPhone] = useState<Phone | null>(null);
  const [folder, setFolder] = useState<string | null>(null);
  const [over, setOver] = useState(false);
  const [step, setStep] = useState("");
  const [problem, setProblem] = useState("");
  const [toProve, setToProve] = useState<Environment | null>(null);
  const [startedWith, setStartedWith] = useState(false);
  const made = useRef<Made>({ key: crypto.randomUUID() });
  const stop = useRef<AbortController | null>(null);
  useEffect(() => () => stop.current?.abort(), []);

  const allowed = can("projects:write") && can("environments:manage") && can("runs:execute");
  const app = program ?? phone;
  const named = (given: string) => setName((old) => old || given);
  const said = async (act: () => Promise<void>) => { setProblem(""); try { await act(); } catch (e) { setProblem((e as Error).message); } };

  const take = (file: File) => said(async () => {
    const [, base = file.name, ending = ""] = /^(.*)\.([^.]+)$/.exec(file.name) ?? [];
    const kind = ending.toLowerCase();
    if (!door) throw new Error("Apps are tested on your own computer. Get the OmniQA app first, under This computer.");
    if (kind === "apk" || kind === "zip") {
      if (kind === "zip" && computer?.platform !== "darwin") throw new Error("iPhone apps can only be tested on a Mac.");
      if (file.size > MOST) throw new Error(`The file is ${bytes(file.size)}. The most is 200 MB.`);
      setPhone({ file, name: base, platform: kind === "apk" ? "android" : "ios" });
      setProgram(null);
    } else {
      setProgram(await door.droppedApp(file));
      setPhone(null);
    }
    named(base);
    setUrl("");
  });
  const drop = (e: DragEvent) => {
    e.preventDefault();
    setOver(false);
    if (startedWith) return;
    const file = e.dataTransfer.files[0], text = e.dataTransfer.getData("text/uri-list") || e.dataTransfer.getData("text/plain");
    if (file) void take(file);
    else if (text) { setUrl(text.split("\n")[0]!.trim()); setProgram(null); setPhone(null); }
  };
  const pick = () => said(async () => {
    const chosen = await door!.chooseApp();
    if (!chosen) return;
    setProgram(chosen); setPhone(null); setUrl(""); named(chosen.name);
  });
  const share = () => said(async () => { const f = await door!.chooseFolder(); if (f) setFolder(f); });

  const begin = async (environment: Environment) => {
    setStep("Starting the tests");
    const run = await request<Run>("POST", ep.runs(environment.project_id), { environment_id: environment.id, kind: "full" }, undefined, { "Idempotency-Key": made.current.key });
    void navigate(`/projects/${environment.project_id}/runs/${run.id}`);
  };
  const working = async (act: (signal: AbortSignal) => Promise<void>) => {
    stop.current?.abort();
    const mine = stop.current = new AbortController();
    setProblem("");
    try {
      await act(mine.signal);
    } catch (e) {
      if (!mine.signal.aborted) setProblem((e as Error).message);
    }
    if (!mine.signal.aborted) setStep("");
  };

  const submit = (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    const f = new FormData(e.currentTarget);
    const text = (field: string) => String(f.get(field) ?? "").trim();
    void working(async (signal) => {
      const m = made.current;
      const site = app ? "" : address(url);
      const chosen = text("agent_id");
      if (!door && !chosen && site && isPrivate(site)) throw new Error("This address only exists on your own computer or network. Open OmniQA in its app for Mac or Windows to test it.");
      setStep("Getting ready");
      let agent: string | null = chosen || null;
      if (door) {
        agent = await connected(door);
        if (program && !(await door.allow("desktop", true)).desktop) throw new Error("OmniQA may not control apps on this computer, so it cannot test this one.");
        if (phone && !(await door.allow("mobile", true)).mobile) throw new Error("OmniQA may not use phones of this computer, so it cannot test this app.");
        await ready(door, agent, { operation: program ? "desktop.discover" : phone ? "mobile.discover" : undefined, folder: folder ?? undefined }, setStep, signal);
      }
      setStep("Adding your app");
      setStartedWith(true);
      m.project ??= await request<Project>("POST", ep.projects, { name: name.trim(), description: text("notes"), workspace_id: text("workspace_id") || spaces.items[0]?.id });
      const id = m.project.id;
      if (phone) {
        m.application ??= await request<Application>("POST", ep.applications(id), { name: name.trim(), kind: phone.platform });
        if (!m.build) {
          setStep("Uploading your app");
          const body = new FormData();
          body.set("application_id", m.application.id);
          body.set("file", phone.file);
          m.build = await send(ep.mobileBuilds(id), { method: "POST", body, signal }).then((r) => r.json() as Promise<MobileBuild>);
        }
      }
      const where = { name: app ? "This computer" : "Website", agent_id: agent };
      const what = program ? { allowed_apps: [program.path] } : phone ? { application_id: m.application!.id, allowed_apps: [m.build!.app_id] }
        : { base_url: site, is_production: f.has("is_production") };
      // The address can have been wrong the first time.
      m.environment = m.environment ? await request<Environment>("PATCH", ep.environment(m.environment.id), { ...where, ...what }) : await request<Environment>("POST", ep.environments(id), { ...where, ...what });
      if (!m.account && text("username")) {
        await request("POST", ep.accounts(m.environment.id), { role: text("role") || "user", username: text("username"), password: String(f.get("password")), login: {} });
        m.account = true;
      }
      if (!m.code && folder) {
        await request("POST", ep.repositories(id), { provider: "local", agent_id: agent, full_name: folder, default_branch: "main" });
        m.code = true;
      }
      if (site) {
        const owner = await request<Ownership>("GET", ep.siteOwnership(m.environment.id));
        if (owner.needed && !owner.proven) return setToProve(m.environment);
      }
      await begin(m.environment);
    });
  };

  if (!allowed) return <><PageHeader title="Test an app" /><p>Your role cannot add apps. Ask someone who manages projects.</p></>;
  if (toProve) return (
    <>
      <PageHeader title="Is this site yours?" />
      <div className="grid max-w-3xl gap-4">
        <Panel><OwnershipView env={toProve} /></Panel>
        {problem && <Note tone="bad">{problem}</Note>}
        <div className="flex flex-wrap items-center gap-3"><Button look="primary" busy={step !== ""} onClick={() => void working(() => begin(toProve))}>Start the tests</Button><p className="text-muted">Without proof, OmniQA only looks: it opens pages and follows links.</p></div>
      </div>
    </>
  );
  return (
    <>
      <PageHeader title="Test an app" />
      <form className="grid max-w-3xl gap-4" onSubmit={submit} onDragOver={(e) => { e.preventDefault(); setOver(true); }} onDragLeave={(e) => { if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setOver(false); }} onDrop={drop}>
        <Panel title="Your app">
          <div className="grid gap-4">
            <TextField label="Name" name="name" required maxLength={120} placeholder="My shop" value={name} disabled={startedWith} onChange={(e) => setName(e.target.value)} />
            {app ? <div className="flex flex-wrap items-center justify-between gap-3 rounded-md border border-control p-3">
              <div className="min-w-0"><p className="font-medium">{app.name}</p><p className="text-muted">{program ? <Code>{program.path}</Code> : `${phone!.platform === "ios" ? "iPhone app" : "Android app"}, ${bytes(phone!.file.size)}`}</p></div>
              <Button look="quiet" disabled={startedWith} onClick={() => { setProgram(null); setPhone(null); }}>Remove</Button></div>
              : <TextField label="Address" name="url" required maxLength={2000} placeholder="https://shop.example.com or localhost:3000" autoComplete="off" value={url} onChange={(e) => setUrl(e.target.value)} />}
            {door && !app && <div className={`grid justify-items-center gap-2 rounded-md border-2 border-dashed p-5 text-center ${over ? "border-accent bg-tint" : "border-control"}`}>
              <p>Or drop an app here: a program of this computer, an Android .apk{computer?.platform === "darwin" && ", or a zipped iPhone simulator .app"}.</p>
              <div className="flex flex-wrap items-end justify-center gap-2"><Button onClick={() => void pick()}>Choose a program</Button>
                <Field label="Phone app">{(p) => <input {...p} type="file" accept=".apk,.zip" className={control} onChange={(e) => { const file = e.target.files?.[0]; if (file) void take(file); }} />}</Field></div>
            </div>}
            {!door && <p className="text-muted">Want to test on your own computer, or a desktop or phone app? <ButtonLink look="quiet" to="/computer">Get the OmniQA app</ButtonLink></p>}
            {!app && <Check name="is_production" label="Real customers use this site" hint="Then somebody has to approve every run." />}
          </div>
        </Panel>
        <Panel title="More to go on (optional)">
          <div className="grid gap-4">
            {can("credentials:manage") && <fieldset className="grid gap-3"><legend className="font-medium">Test login</legend><p className="text-muted">Use an account made for tests. The password is encrypted and never shown again. You can add more accounts later.</p>
              <div className="grid gap-4 sm:grid-cols-3"><TextField label="Username or email" name="username" maxLength={300} autoComplete="off" /><TextField label="Password" name="password" type="password" maxLength={1000} autoComplete="new-password" /><TextField label="Kind of user" name="role" defaultValue="user" pattern="[a-z0-9][a-z0-9_\-]{0,59}" title="Small letters and digits, such as customer" /></div></fieldset>}
            <TextArea label="Notes" name="notes" maxLength={2000} hint="What the app is for, and what matters most in it." disabled={startedWith} />
            {door && can("integrations:manage") && <div className="grid justify-items-start gap-2"><p className="font-medium">Source code</p>{folder ? <div className="flex items-center gap-3"><Code>{folder}</Code><Button look="quiet" onClick={() => setFolder(null)}>Remove</Button></div> : <Button onClick={() => void share()}>Choose its folder</Button>}<p className="text-xs text-muted">With it, bugs name the likely file and line. OmniQA only reads it.</p></div>}
            {!door && agents.items.some((a) => !a.revoked_at) && <SelectField label="Test from" name="agent_id"><option value="">OmniQA cloud</option>{agents.items.filter((a) => !a.revoked_at).map((a) => <option key={a.id} value={a.id}>{a.name}</option>)}</SelectField>}
            {spaces.items.length > 1 && <SelectField label="Workspace" name="workspace_id" disabled={startedWith}>{spaces.items.map((w) => <option key={w.id} value={w.id}>{w.name}</option>)}</SelectField>}
          </div>
        </Panel>
        {problem && <Note tone="bad">{problem}</Note>}
        <div className="flex flex-wrap items-center gap-3"><Button type="submit" look="primary" busy={step !== ""} disabled={!spaces.items.length}>Start</Button>{step && <p role="status">{step}…</p>}</div>
      </form>
    </>
  );
}
