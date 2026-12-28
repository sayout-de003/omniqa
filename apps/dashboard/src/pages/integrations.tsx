import { type FormEvent, useState } from "react";
import { useSearchParams } from "react-router";
import { ep } from "../api/endpoints";
import { useAction, useCan, useList } from "../api/hooks";
import type { Agent, Integration, Tracker, TrackerProject } from "../api/types";
import { Button, Check, Code, Confirm, CopyValue, Dialog, Empty, FormError, ListTable, Load, Note, Panel, SecretOnce, SelectField, Status, TextField, Time } from "../components/ui";
import { leave } from "../lib/leave";
import { AddAgent } from "./connect";

export const HOSTS: Record<string, string> = { github: "GitHub", gitlab: "GitLab", bitbucket: "Bitbucket" };
const reasons: Record<string, string> = {
  installation_pending: "GitHub has not approved the installation yet. An owner of the GitHub organization may need to accept it.", installation_denied: "Your GitHub account cannot access that installation.",
  wrong_account: "Someone else started this connection. Start it again from your own account.", access_denied: "The access was not granted.", invalid_state: "This request has expired or was already used. Start again.",
};
const read = (e: FormEvent<HTMLFormElement>) => { e.preventDefault(); return new FormData(e.currentTarget); };
const text = (f: FormData, k: string) => String(f.get(k) ?? "").trim();
const isOn = (state: string) => state === "connected" || state === "ready";

export function Integrations() {
  const can = useCan();
  const manage = can("integrations:manage");
  const [params] = useSearchParams();
  const answered = Object.keys(HOSTS).find((k) => params.has(k));
  const ok = answered && params.get(answered) === "connected";
  const hosts = useList<Integration>(ep.integrations);
  const agents = useList<Agent>(ep.agents, undefined, { every: 15_000 });
  const act = useAction();
  const [adding, setAdding] = useState(false);
  return (
    <div className="grid gap-4">
      {answered && <p role="status" className={`rounded-lg border bg-panel p-3 ${ok ? "border-good" : "border-bad"}`}>{ok ? `${HOSTS[answered]} is connected. You can now add its repositories to a project, under Connections.` : `${HOSTS[answered]} could not be connected. ${reasons[params.get("reason") ?? ""] ?? "Try again."}`}</p>}
      <Panel title="Code hosts" flush actions={manage && <Button onClick={() => setAdding(true)}>Connect a code host</Button>}><ListTable q={hosts} label="Code hosts" empty={<Empty title="No code host connected">GitHub, GitLab or Bitbucket. OmniQA reads the repositories you choose and reports results on pull requests.</Empty>} columns={[
        { head: "Name", wide: true, cell: (i) => <>{i.name}{i.base_url && <p className="text-muted">{i.base_url}</p>}</> },
        { head: "Connected with", cell: (i) => (i.kind === "github" ? "GitHub app" : i.auth === "token" ? "Access token" : "Sign-in") }, { head: "May", cell: (i) => (i.access === "read" ? "Read only" : "Read, and report results") },
        { head: "State", wide: true, cell: (i) => <><Status value={i.state} label={i.state === "pending_authorization" ? "Not finished" : undefined} />{i.state_detail && <p className="text-muted">{i.state_detail}</p>}</> }, { head: "Added", cell: (i) => <Time value={i.created_at} /> },
        { head: "Actions", cell: (i) => manage && <Confirm look="quiet" label="Disconnect" title={`Disconnect ${i.name}?`} text={i.auth === "token" ? "Its repositories can no longer be analyzed, and pull requests get no results. The token itself stays valid: revoke it at the service too." : "Its repositories can no longer be analyzed, and pull requests get no results."} confirm="Disconnect" onConfirm={() => act.mutate({ method: "DELETE", path: ep.integration(i.id) })} /> },
      ]} /></Panel>
      <Trackers manage={manage} />
      <Panel title="Local agents" flush actions={manage && <AddAgent />}><ListTable q={agents} label="Local agents" empty={<Empty title="No local agents">An agent runs on your own machine. It reaches localhost, private networks, local folders, and desktop and mobile applications.</Empty>} columns={[
        { head: "Name", cell: (a) => a.name }, { head: "State", cell: (a) => a.revoked_at ? <Status value="rejected" label="Revoked" /> : a.online ? <Status value="ready" label="Online" /> : <>Last seen <Time value={a.last_seen_at} /></> }, { head: "Version", cell: (a) => a.version || "–" }, { head: "Folders it may read", wide: true, cell: (a) => a.local_paths.length ? a.local_paths.map((p) => <div key={p}><Code>{p}</Code></div>) : "None" },
        { head: "Actions", cell: (a) => manage && !a.revoked_at && <Confirm look="quiet" label="Revoke" title={`Revoke ${a.name}?`} text="It stops working right away. To use that machine again, add a new agent." confirm="Revoke agent" onConfirm={() => act.mutate({ method: "DELETE", path: ep.agent(a.id) })} /> },
      ]} /></Panel>
      <Dialog title="Connect a code host" open={adding} onClose={() => setAdding(false)}><ConnectHost done={() => setAdding(false)} /></Dialog>
    </div>
  );
}

export function ConnectHost({ done }: { done: () => void }) {
  const [host, setHost] = useState("github");
  const [way, setWay] = useState("token");
  const [server, setServer] = useState("");
  const go = useAction<{ url: string }>({ quiet: true, onSuccess: (r) => leave(r.url) });
  const token = useAction({ quiet: true, done: `${HOSTS[host]} connected`, onSuccess: done });
  const gitlab = host === "gitlab", own = gitlab && server.trim() !== "" && !/^https:\/\/gitlab\.com\/?$/.test(server.trim());
  const change = (v: string) => { setHost(v); go.reset(); token.reset(); };
  const pick = <SelectField label="Service" value={host} onChange={(e) => change(e.target.value)}>{Object.entries(HOSTS).map(([k, l]) => <option key={k} value={k}>{l}</option>)}</SelectField>;
  if (host === "github") return <div className="grid gap-4">{pick}<p>You install the OmniQA GitHub app and choose which repositories it may read. It only gets the ones you select.</p><FormError error={go.error} /><Button look="primary" busy={go.isPending} onClick={() => go.mutate({ path: ep.githubConnect })}>Install the GitHub app</Button></div>;
  return (
    <form className="grid gap-4" autoComplete="off" onSubmit={(e) => {
      const f = read(e), access = f.get("access"), base = gitlab ? { base_url: server.trim() || null } : {};
      if (way === "token") token.mutate({ path: ep.hostToken(host), body: { token: f.get("token"), access, ...base, ...(!gitlab && { repository: text(f, "repository") }) } });
      else go.mutate({ path: ep.hostConnect(host), body: { access, ...base, ...(own && { client_id: text(f, "client_id"), client_secret: f.get("client_secret") }) } });
    }}>
      {pick}
      <fieldset className="grid gap-1"><legend className="mb-1 font-medium">How to connect</legend>
        <Check type="radio" name="way" value="token" checked={way === "token"} onChange={() => setWay("token")} label="Access token for one project (recommended)" hint="OmniQA can only open that one project." />
        <Check type="radio" name="way" value="oauth" checked={way === "oauth"} onChange={() => setWay("oauth")} label={`Sign in with ${HOSTS[host]}`} hint={`Quicker, but ${HOSTS[host]} then lets OmniQA open every repository of your account.`} /></fieldset>
      {way === "oauth" && <Note>This access covers all repositories that your {HOSTS[host]} account can open, not only the ones you add to a project. Use an access token if you want to limit it.</Note>}
      {gitlab && <TextField label="Address of your GitLab server (optional)" type="url" value={server} onChange={(e) => setServer(e.target.value)} placeholder="https://gitlab.com" hint="It must be reachable from the internet." />}
      {way === "token" ? <>
        {!gitlab && <TextField label="Repository" name="repository" required placeholder="workspace/repository" hint="The one that the token belongs to." />}
        <TextField label="Access token" name="token" type="password" required minLength={8} autoComplete="off" hint={gitlab ? "In GitLab: the project’s Settings, Access tokens. Stored encrypted and never shown again." : "In Bitbucket: the repository’s settings, Access tokens. Stored encrypted and never shown again."} />
      </> : own && <><TextField label="Application id" name="client_id" required hint="From an OAuth application that you create on your GitLab server." /><TextField label="Application secret" name="client_secret" type="password" required autoComplete="off" /></>}
      <SelectField label="OmniQA may" name="access"><option value="write">Read code, report results and open requests with fixes</option><option value="read">Only read code</option></SelectField>
      <FormError error={token.error ?? go.error} /><Button type="submit" look="primary" busy={token.isPending || go.isPending}>{way === "token" ? "Connect" : `Continue to ${HOSTS[host]}`}</Button>
    </form>
  );
}

// ------------------------------------------------------------------ Jira and Linear
function Trackers({ manage }: { manage: boolean }) {
  const q = useList<Tracker>(ep.trackers);
  const act = useAction();
  const [adding, setAdding] = useState(false);
  const [open, setOpen] = useState<string | null>(null);
  const shown = q.items.find((t) => t.id === open);
  return (
    <>
      <Panel title="Issue trackers" flush actions={manage && <Button onClick={() => setAdding(true)}>Connect Jira or Linear</Button>}><ListTable q={q} label="Issue trackers" empty={<Empty title="No issue tracker connected">Turn findings into issues in Jira or Linear, and keep the status the same on both sides.</Empty>} columns={[
        { head: "Name", wide: true, cell: (t) => t.name }, { head: "State", wide: true, cell: (t) => <><Status value={t.state} />{t.state_detail && <p className="text-muted">{t.state_detail}</p>}{t.webhook_detail && <p className="text-warn">{t.webhook_detail}</p>}</> },
        { head: "Status sync", cell: (t) => (t.sync ? "On" : "Off") }, { head: "Last message received", cell: (t) => <Time value={t.webhook_last_received_at} /> },
        { head: "Actions", cell: (t) => manage && <div className="flex gap-1"><Button look="quiet" onClick={() => setOpen(t.id)}>Settings</Button><Confirm look="quiet" label="Disconnect" title={`Disconnect ${t.name}?`} text="The issues stay there. Their links to findings are removed." confirm="Disconnect" onConfirm={() => act.mutate({ method: "DELETE", path: ep.tracker(t.id) })} /></div> },
      ]} /></Panel>
      <Dialog title="Connect Jira or Linear" open={adding} onClose={() => setAdding(false)}><AddTracker done={() => setAdding(false)} /></Dialog>
      <Dialog title={shown?.name ?? ""} open={!!shown} onClose={() => setOpen(null)}>{shown && <TrackerSettings t={shown} />}</Dialog>
    </>
  );
}
function AddTracker({ done }: { done: () => void }) {
  const [kind, setKind] = useState("jira");
  const a = useAction<Tracker & { webhook_secret: string | null }>({ quiet: true, done: "Connected" });
  const t = a.data;
  if (t) return (
    <div className="grid gap-4">
      {t.webhook_detail ? <><Note>{t.webhook_detail}</Note>{t.webhook_url && <CopyValue label="Webhook address" value={t.webhook_url} />}{t.webhook_secret && <SecretOnce value={t.webhook_secret} note="The webhook’s secret. It is shown only now." />}</> : <p>{t.name} is connected. There is nothing more to set up.</p>}
      <div><Button look="primary" onClick={done}>Done</Button></div>
    </div>
  );
  return (
    <form className="grid gap-4" autoComplete="off" onSubmit={(e) => { const f = read(e); a.mutate({ path: ep.trackers, body: { kind, token: f.get("token"), ...(kind === "jira" && { site: text(f, "site"), email: text(f, "email") }) } }); }}>
      <SelectField label="Service" value={kind} onChange={(e) => setKind(e.target.value)}><option value="jira">Jira Cloud</option><option value="linear">Linear</option></SelectField>
      {kind === "jira" && <><TextField label="Site" name="site" type="url" required placeholder="https://your-team.atlassian.net" /><TextField label="Email of the account" name="email" type="email" required hint="The account that made the token. Issues are created in its name." /></>}
      <TextField label={kind === "jira" ? "Atlassian API token" : "Linear API key"} name="token" type="password" required minLength={8} autoComplete="off" hint="Stored encrypted and never shown again." />
      <FormError error={a.error} /><Button type="submit" look="primary" busy={a.isPending}>Connect</Button>
    </form>
  );
}
export function useTrackerProjects(id: string | null) {
  const can = useCan()("findings:write");
  return useList<TrackerProject>(id && can ? ep.trackerProjects(id) : null);
}
function TrackerSettings({ t }: { t: Tracker }) {
  const projects = useTrackerProjects(isOn(t.state) ? t.id : null);
  const save = useAction({ quiet: true, done: "Saved" });
  return (
    <form className="grid gap-4" autoComplete="off" onSubmit={(e) => { const f = read(e), secret = text(f, "webhook_secret"); save.mutate({ method: "PATCH", path: ep.tracker(t.id), body: { sync: f.has("sync"), ...(projects.isSuccess && { default_project: f.get("default_project") || null }), ...(secret && { webhook_secret: secret }) } }); }}>
      {projects.error ? <FormError error={projects.error} /> : <Load q={{ ...projects, data: projects.isSuccess || projects.fetchStatus === "idle" ? projects.items : undefined }}>{(all) => <SelectField label="Create issues in" name="default_project" defaultValue={t.default_project ?? ""} disabled={!all.length}><option value="">Ask each time</option>{all.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}</SelectField>}</Load>}
      <Check name="sync" defaultChecked={t.sync} label="Keep the status the same on both sides" hint="An issue that is closed there marks the finding as fixed here. It is only “verified fixed” after OmniQA tests it again." />
      {t.webhook_detail && <Note>{t.webhook_detail}</Note>}
      {t.webhook_url && <CopyValue label="Webhook address" value={t.webhook_url} />}
      {t.kind === "linear" && t.webhook_detail && <TextField label="Signing secret of the webhook" name="webhook_secret" type="password" minLength={8} autoComplete="off" hint="Linear shows it after you add the webhook there." />}
      <FormError error={save.error} /><Button type="submit" look="primary" busy={save.isPending}>Save</Button>
    </form>
  );
}
