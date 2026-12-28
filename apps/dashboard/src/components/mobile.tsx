import { type FormEvent, useState } from "react";
import { send } from "../api/client";
import { ep } from "../api/endpoints";
import { useAction, useCan, useGet, useList, useTask } from "../api/hooks";
import type { Application, Environment, MobileBuild, MobileSettings } from "../api/types";
import { bytes, lines, plural } from "../lib/format";
import { chosenFile } from "../lib/values";
import { AgentOptions, WithAgent } from "../pages/connect";
import { Button, Code, Confirm, control, Dialog, Empty, Field, FormError, ListTable, Load, Note, Panel, SelectField, Status, TextArea, TextField, Time } from "./ui";

const PLATFORMS: Record<string, string> = { android: "Android", ios: "iOS simulator" };
export const isMobileApp = (a: Application) => a.kind in PLATFORMS;
const MOST = 200 * 1024 ** 2;

/** An application and an environment that ties it to a local agent. The cloud has no devices. */
export function MobileApp({ projectId, apps, done }: { projectId: string; apps: Application[]; done: (e: Environment) => void }) {
  const can = useCan()("integrations:manage");
  const mobile = apps.filter(isMobileApp);
  const [chosen, setChosen] = useState(mobile[0]?.id ?? "");
  const makeApp = useAction<Application>({ quiet: true });
  const makeEnv = useAction<Environment>({ quiet: true, done: "Mobile application connected", onSuccess: done });
  const submit = async (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    const f = new FormData(e.currentTarget);
    try {
      // When only the environment failed, the application made before is used again.
      const id = chosen || (makeApp.data ?? await makeApp.mutateAsync({ path: ep.applications(projectId), body: { name: f.get("app"), kind: f.get("kind") } })).id;
      await makeEnv.mutateAsync({ path: ep.environments(projectId), body: { name: f.get("name"), application_id: id, agent_id: f.get("agent_id"), allowed_apps: lines(String(f.get("apps"))) } });
    } catch { /* shown below */ }
  };
  return (
    <div className="grid gap-4">
      <Note>Mobile tests run on a device, emulator or simulator that is connected to one of your own machines. That machine needs a local agent, started with <Code>--mobile</Code>.</Note>
      <WithAgent>{(agents) => !can && !mobile.length ? <p>Someone who may manage integrations has to add the application first.</p> : (
        <form className="grid gap-4" onSubmit={(e) => void submit(e)}>
          {mobile.length > 0 && <SelectField label="Application" value={chosen} onChange={(e) => setChosen(e.target.value)}>{mobile.map((a) => <option key={a.id} value={a.id}>{a.name} ({PLATFORMS[a.kind]})</option>)}{can && <option value="">New application</option>}</SelectField>}
          {!chosen && <div className="grid gap-4 sm:grid-cols-2"><TextField label="Application name" name="app" required maxLength={120} disabled={!!makeApp.data} /><SelectField label="Platform" name="kind" disabled={!!makeApp.data}>{Object.entries(PLATFORMS).map(([k, l]) => <option key={k} value={k}>{l}</option>)}</SelectField></div>}
          <SelectField label="Local agent" name="agent_id"><AgentOptions agents={agents} /></SelectField>
          <TextField label="Environment name" name="name" required maxLength={80} defaultValue="Mobile" />
          <TextArea label="Package or bundle ids it may control" name="apps" required mono placeholder="com.example.shop" hint="One per line. The agent never touches any other application." />
          <FormError error={makeApp.error ?? makeEnv.error} /><Button type="submit" look="primary" busy={makeApp.isPending || makeEnv.isPending}>Connect application</Button>
        </form>)}</WithAgent>
    </div>
  );
}

export function MobileBuilds({ projectId, apps }: { projectId: string; apps: Application[] }) {
  const can = useCan();
  const mobile = apps.filter(isMobileApp);
  const q = useList<MobileBuild>(ep.mobileBuilds(projectId));
  const [open, setOpen] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const upload = useTask((body: FormData) => send(ep.mobileBuilds(projectId), { method: "POST", body }).then((r) => r.json() as Promise<MobileBuild>), { quiet: true, done: "Build uploaded", onSuccess: () => close() });
  const remove = useAction({ done: "Build deleted" });
  const close = () => { setOpen(false); setProblem(null); upload.reset(); };
  const submit = (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    const file = chosenFile(e.currentTarget);
    if (!file) return;
    if (file.size > MOST) return setProblem(`The file is ${bytes(file.size)}. The most is 200 MB.`);
    setProblem(null);
    const body = new FormData();
    body.set("application_id", String(new FormData(e.currentTarget).get("application_id")));
    body.set("file", file);
    upload.mutate(body);
  };
  return (
    <Panel title="Mobile builds" flush actions={can("runs:execute") && <Button onClick={() => setOpen(true)}>Upload build</Button>}>
      <ListTable q={q} label="Mobile builds" empty={<Empty title="No builds">Upload an APK, or a zipped .app for the iOS simulator. Or test an app that is on the device already.</Empty>} columns={[
        { head: "Application", wide: true, cell: (b) => <>{apps.find((a) => a.id === b.application_id)?.name ?? "–"}<p className="text-muted"><Code>{b.app_id}</Code></p></> }, { head: "Version", cell: (b) => <>{b.version_name || "–"}{b.version_code && ` (${b.version_code})`}</> },
        { head: "Platform", cell: (b) => <>{PLATFORMS[b.platform] ?? b.platform}{b.min_os && <p className="text-muted">From {b.min_os}</p>}</> }, { head: "Asks for", cell: (b) => (b.permissions.length ? <details><summary className="cursor-pointer">{plural(b.permissions.length, "permission")}</summary><ul>{b.permissions.map((p) => <li key={p}><Code>{p}</Code></li>)}</ul></details> : "–") },
        { head: "Size", right: true, cell: (b) => bytes(b.size) }, { head: "Uploaded", cell: (b) => <Time value={b.created_at} /> },
        { head: "Actions", cell: (b) => can("environments:manage") && <Confirm look="quiet" label="Delete" title={`Delete ${b.app_id} ${b.version_name}?`} text="Environments that use this build need another one before their next run." confirm="Delete build" onConfirm={() => remove.mutate({ method: "DELETE", path: ep.mobileBuild(b.id) })} /> },
      ]} />
      <Dialog title="Upload build" open={open} onClose={close}>
        <form className="grid gap-4" onSubmit={submit}>
          <SelectField label="Application" name="application_id">{mobile.map((a) => <option key={a.id} value={a.id}>{a.name} ({PLATFORMS[a.kind]})</option>)}</SelectField>
          <Field label="File" error={problem} hint="An APK, or a zipped .app that was built for the iOS simulator. At most 200 MB.">{(p) => <input {...p} type="file" name="file" required accept=".apk,.zip" className={control} />}</Field>
          {upload.isPending && <p role="status">Uploading. Keep this page open.</p>}
          <FormError error={upload.error} /><Button type="submit" look="primary" busy={upload.isPending}>Upload</Button>
        </form>
      </Dialog>
    </Panel>
  );
}

export function MobileSettingsForm({ env, done }: { env: Environment; done: () => void }) {
  const manage = useCan()("environments:manage");
  const q = useGet<MobileSettings>(ep.mobileSettings(env.id));
  const builds = useList<MobileBuild>(env.application_id ? ep.mobileBuilds(env.project_id) : null, { application_id: env.application_id, limit: 200 });
  const [picked, setPicked] = useState<string | null>(null);
  const [wanted, setWanted] = useState("");
  const save = useAction({ quiet: true, done: "Saved", onSuccess: done });
  const allow = useAction({ quiet: true, done: "Allowed. You can save now.", onSuccess: () => save.reset() });
  return (
    <div className="grid gap-4">
      <p className="text-muted">Mobile tests run through the local agent of this environment, on a device that is connected to it.</p>
      <Load q={q}>{(s) => {
        const source = picked ?? s.build_id ?? (s.installed_app_id ? "installed" : "");
        return <>
          {s.problem ? <Note>{s.problem}</Note> : <Status value="ready" label={`Ready to test ${s.app_id ?? "the application"}${s.version ? ` ${s.version}` : ""}`} />}
          <form className="grid gap-4" onSubmit={(e) => {
            e.preventDefault();
            const f = new FormData(e.currentTarget), installed = source === "installed" ? String(f.get("installed")).trim() : null;
            setWanted(installed ?? builds.items.find((b) => b.id === source)?.app_id ?? "");
            save.mutate({ method: "PUT", path: ep.mobileSettings(env.id), body: { build_id: installed === null ? source || null : null, installed_app_id: installed, device: String(f.get("device")).trim() || null } });
          }}>
            <SelectField label="What to test" value={source} disabled={!manage} onChange={(e) => setPicked(e.target.value)}><option value="">The newest build</option>{builds.items.map((b) => <option key={b.id} value={b.id}>{b.app_id} {b.version_name}{b.version_code && ` (${b.version_code})`}</option>)}<option value="installed">An app that is on the device already</option></SelectField>
            {source === "installed" && <TextField label="Package or bundle id" name="installed" required maxLength={200} disabled={!manage} defaultValue={s.installed_app_id ?? ""} placeholder="com.example.shop" />}
            <TextField label="Device (optional)" name="device" maxLength={200} disabled={!manage} defaultValue={s.device ?? ""} placeholder="emulator-5554" hint="A device id, emulator name or simulator name. Empty: the agent’s default device." />
            <FormError error={save.error ?? allow.error} />
            {save.error?.code === "app_not_allowed" && wanted && <div><Button busy={allow.isPending} onClick={() => allow.mutate({ method: "PATCH", path: ep.environment(env.id), body: { allowed_apps: [...env.allowed_apps, wanted] } })}>Allow {wanted} in this environment</Button></div>}
            {manage && <div><Button type="submit" look="primary" busy={save.isPending}>Save</Button></div>}
          </form></>;
      }}</Load>
    </div>
  );
}
