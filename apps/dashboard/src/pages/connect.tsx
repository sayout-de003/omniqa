import { type FormEvent, type ReactNode, useState } from "react";
import { ep } from "../api/endpoints";
import { useAction, useCan, useGet, useList } from "../api/hooks";
import type { Agent, Application, DeploymentTrigger, Environment, Integration, Page, Repository, RepositoryWebhook, TestAccount } from "../api/types";
import { isMobileApp, MobileApp, MobileBuilds, MobileSettingsForm } from "../components/mobile";
import { OwnershipView } from "../components/ownership";
import { ResetHookView } from "../components/reset-hook";
import { StartConfigurationView } from "../components/start-configuration";
import { Button, ButtonLink, Check, Code, Confirm, CopyValue, Dialog, Empty, Facts, FormError, ListTable, Load, PageHeader, Panel, SecretOnce, SelectField, Status, Tag, TextArea, TextField, Time } from "../components/ui";
import { lines, words } from "../lib/format";
import { ConnectHost, HOSTS } from "./integrations";
import { useProjectId } from "./project";

type Kind = "url" | "host" | "public" | "local" | "desktop" | "mobile";
const kinds: { key: Kind; title: string; text: string }[] = [
  { key: "url", title: "Website", text: "A hosted site, or localhost through a local agent." },
  { key: "host", title: "Code repository", text: "On GitHub, GitLab or Bitbucket. Links failures to code and allows repair proposals." },
  { key: "public", title: "Public repository", text: "By its https address, without an account. Read only." },
  { key: "local", title: "Local folder", text: "Source code on a machine that runs the local agent." },
  { key: "desktop", title: "Desktop application", text: "Controlled by the local agent on your own machine." },
  { key: "mobile", title: "Mobile application", text: "Android and iOS, on a device of your local agent." },
];

export function Connect() {
  const id = useProjectId();
  const can = useCan();
  const [kind, setKind] = useState<Kind | null>(null);
  const [webhookFor, setWebhookFor] = useState<Repository | null>(null);
  const [resetFor, setResetFor] = useState<Environment | null>(null);
  const [ownerFor, setOwnerFor] = useState<Environment | null>(null);
  const [startFor, setStartFor] = useState<Repository | null>(null);
  const [mobileFor, setMobileFor] = useState<Environment | null>(null);
  const [accountsFor, setAccountsFor] = useState<Environment | null>(null);
  const envs = useList<Environment>(ep.environments(id), undefined, { every: 10_000 });
  const repos = useList<Repository>(ep.repositories(id), undefined, { every: 10_000 });
  const apps = useList<Application>(ep.applications(id), { limit: 200 });
  const isMobile = (e: Environment) => apps.items.some((x) => x.id === e.application_id && isMobileApp(x));
  const act = useAction();
  const allowed = (k: Kind) => can(k === "host" || k === "public" || k === "local" ? "integrations:manage" : "environments:manage");
  const close = () => setKind(null);
  return (
    <>
      <PageHeader title="Connections" />
      <Panel title="Connect an application">
        <ul className="grid gap-2 sm:grid-cols-2 xl:grid-cols-3">
          {kinds.map((k) => (
            <li key={k.key}><button type="button" disabled={!allowed(k.key)} onClick={() => setKind(k.key)} className="h-full w-full rounded-md border border-control p-3 text-left hover:bg-raised disabled:opacity-55">
              <span className="block font-medium">{k.title}</span><span className="text-muted">{k.text}</span></button></li>
          ))}
        </ul>
      </Panel>
      <div className="mt-4 grid gap-4">
        <Panel title="Environments" flush>
          <ListTable q={envs} label="Environments" empty={<Empty title="No environments">Connect a website to begin.</Empty>} columns={[
            { head: "Name", cell: (e) => <>{e.name} {e.is_production && <Tag>Production</Tag>}</> },
            { head: "Address", wide: true, cell: (e) => <Code>{e.base_url || "–"}</Code> },
            { head: "State", wide: true, cell: (e) => <><Status value={e.state} />{e.state_detail && <p className="text-muted">{e.state_detail}</p>}</> },
            { head: "Allowed", cell: (e) => [e.allow_destructive && "Deleting data", e.allow_security_active && "Active security tests"].filter(Boolean).join(", ") || "Safe tests only" },
            { head: "Actions", cell: (e) => <div className="flex gap-1">
              <Button look="quiet" onClick={() => act.mutate({ path: ep.environmentCheck(e.id) })} disabled={!can("environments:manage")}>Check</Button>
              <Button look="quiet" onClick={() => setAccountsFor(e)}>Test accounts</Button>{e.base_url && <><Button look="quiet" onClick={() => setOwnerFor(e)}>Ownership</Button><Button look="quiet" onClick={() => setResetFor(e)}>Reset data</Button></>}{isMobile(e) && <Button look="quiet" onClick={() => setMobileFor(e)}>Build and device</Button>}{can("environments:manage") && <Confirm look="quiet" label="Remove" title={`Remove ${e.name}?`} text="Its test accounts, runs and visual baselines are deleted." confirm="Remove environment" onConfirm={() => act.mutate({ method: "DELETE", path: ep.environment(e.id) })} />}</div> },
          ]} />
        </Panel>
        <Panel title="Source code" flush>
          <ListTable q={repos} label="Source code" empty={<Empty title="No source code connected">Without it, OmniQA tests from the outside only and cannot point to code.</Empty>} columns={[
            { head: "Repository", wide: true, cell: (r) => <Code>{r.full_name}</Code> }, { head: "Type", cell: (r) => HOSTS[r.provider] ?? { git: "Public", local: "Local folder" }[r.provider as "git" | "local"] }, { head: "Branch", cell: (r) => <Code>{r.default_branch}</Code> },
            { head: "State", wide: true, cell: (r) => <><Status value={r.state} />{r.state_detail && <p className="text-muted">{r.state_detail}</p>}</> },
            { head: "Actions", cell: (r) => <div className="flex gap-1"><Button look="quiet" onClick={() => setStartFor(r)}>How it starts</Button>{can("integrations:manage") && <><Button look="quiet" onClick={() => act.mutate({ path: ep.repositoryCheck(r.id) })}>Check</Button>{(r.provider === "gitlab" || r.provider === "bitbucket") && <Button look="quiet" onClick={() => setWebhookFor(r)}>Webhook</Button>}<Confirm look="quiet" label="Disconnect" title="Disconnect this source code?" text="Findings keep the code references they already have." confirm="Disconnect" onConfirm={() => act.mutate({ method: "DELETE", path: ep.repository(r.id) })} /></>}</div> },
          ]} />
        </Panel>
        {apps.items.some(isMobileApp) && <MobileBuilds projectId={id} apps={apps.items} />}
        <DeploymentTriggers projectId={id} envs={envs.items} repos={repos.items} />
      </div>
      <Dialog title={`Reset data of ${resetFor?.name ?? ""}`} open={resetFor !== null} onClose={() => setResetFor(null)}>{resetFor && <ResetHookView env={resetFor} />}</Dialog>
      <Dialog title={`Ownership of ${ownerFor?.name ?? ""}`} open={ownerFor !== null} onClose={() => setOwnerFor(null)}>{ownerFor && <OwnershipView env={ownerFor} />}</Dialog>
      <Dialog title={`How ${startFor?.full_name ?? ""} starts`} open={startFor !== null} onClose={() => setStartFor(null)}>{startFor && <StartConfigurationView repo={startFor} envs={envs.items} />}</Dialog>
      <Dialog title={`Build and device for ${mobileFor?.name ?? ""}`} open={mobileFor !== null} onClose={() => setMobileFor(null)}>{mobileFor && <MobileSettingsForm env={envs.items.find((e) => e.id === mobileFor.id) ?? mobileFor} done={() => setMobileFor(null)} />}</Dialog>
      <Dialog title={`Webhook of ${webhookFor?.full_name ?? ""}`} open={webhookFor !== null} onClose={() => setWebhookFor(null)}>{webhookFor && <Webhook repo={webhookFor} />}</Dialog>
      <Dialog title={kinds.find((k) => k.key === kind)?.title ?? ""} open={kind !== null} onClose={close}>
        {kind === "url" && <Website projectId={id} done={(e) => { close(); setAccountsFor(e); }} />}
        {kind === "host" && <HostRepository projectId={id} done={close} />}
        {kind === "public" && <PublicRepository projectId={id} done={close} />}
        {kind === "local" && <LocalFolder projectId={id} done={close} />}
        {kind === "desktop" && <DesktopApp projectId={id} done={close} />}
        {kind === "mobile" && <MobileApp projectId={id} apps={apps.items} done={(e) => { close(); setMobileFor(e); }} />}
      </Dialog>
      <Dialog title={`Test accounts for ${accountsFor?.name ?? ""}`} open={accountsFor !== null} onClose={() => setAccountsFor(null)}>{accountsFor && <Accounts env={accountsFor} />}</Dialog>
    </>
  );
}

const NeedAgent = () => <div className="grid justify-items-start gap-3"><p>This needs a local agent. It runs on your machine and connects out to OmniQA, so you don’t open any port.</p><ButtonLink to="/settings/integrations">Add a local agent</ButtonLink></div>;
const useAgents = () => { const q = useList<Agent>(ep.agents); return { ...q, items: q.items.filter((a) => !a.revoked_at) }; };
export const AgentOptions = ({ agents }: { agents: Agent[] }) => <>{agents.map((a) => <option key={a.id} value={a.id}>{a.name}</option>)}</>;

function Website({ projectId, done }: { projectId: string; done: (e: Environment) => void }) {
  const agents = useAgents();
  const a = useAction<Environment>({ quiet: true, done: "Connected. OmniQA is checking the address.", onSuccess: done });
  const submit = (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    const f = new FormData(e.currentTarget);
    a.mutate({ path: ep.environments(projectId), body: {
      name: f.get("name"), base_url: f.get("base_url"), agent_id: f.get("agent_id") || null, openapi_url: f.get("openapi_url") || null,
      allowed_hosts: lines(String(f.get("hosts"))),
      is_production: f.has("is_production"), allow_destructive: f.has("allow_destructive"), allow_security_active: f.has("allow_security_active"), authorization_confirmed: f.has("allow_security_active"),
    } });
  };
  return (
    <form onSubmit={submit} className="grid gap-4">
      <TextField label="Address" name="base_url" type="url" required placeholder="https://staging.example.com" error={a.error?.fields.base_url} />
      <TextField label="Environment name" name="name" required defaultValue="Staging" />
      <SelectField label="Reach it from" name="agent_id" hint="Choose a local agent for localhost or a private network."><option value="">OmniQA cloud</option><AgentOptions agents={agents.items} /></SelectField>
      <details><summary className="cursor-pointer font-medium">More options</summary><div className="mt-3 grid gap-4">
        <TextField label="OpenAPI address (optional)" name="openapi_url" type="url" />
        <TextArea label="Other hosts the tests may contact" name="hosts" mono hint="One per line. All other hosts are blocked." />
        <div><Check name="is_production" label="This is production" hint="Every run needs approval." />
          <Check name="allow_destructive" label="Tests may delete data" />
          <Check name="allow_security_active" label="Run active security tests" hint="By checking this you confirm that you are authorized to test this system." /></div>
      </div></details>
      <FormError error={a.error} />
      <Button type="submit" look="primary" busy={a.isPending}>Connect website</Button>
    </form>
  );
}

function HostRepository({ projectId, done }: { projectId: string; done: () => void }) {
  const all = useList<Integration>(ep.integrations, { limit: 200 });
  const list = all.items.filter((i) => i.state === "connected");
  const [chosen, setChosen] = useState("");
  const [connecting, setConnecting] = useState(false);
  const host = list.find((i) => i.id === chosen) ?? list[0];
  const repos = useGet<Page<{ full_name: string; default_branch: string }>>(host ? ep.hostRepositories(host.id) : null);
  const add = useAction({ quiet: true, done: "Repository connected", onSuccess: done });
  if (connecting) return <ConnectHost done={() => setConnecting(false)} />;
  return <Load q={{ ...all, data: all.isSuccess ? list : undefined }}>{() => !host ? <div className="grid justify-items-start gap-3"><p>First connect the service that holds your code.</p><Button look="primary" onClick={() => setConnecting(true)}>Connect a code host</Button></div> : (
    <form className="grid gap-4" onSubmit={(e) => {
      e.preventDefault();
      const name = String(new FormData(e.currentTarget).get("full_name"));
      add.mutate({ path: ep.repositories(projectId), body: { provider: host.kind, integration_id: host.id, full_name: name, default_branch: repos.data?.items.find((r) => r.full_name === name)?.default_branch } });
    }}>
      <SelectField label="Connection" value={host.id} onChange={(e) => setChosen(e.target.value)}>{list.map((i) => <option key={i.id} value={i.id}>{i.name}</option>)}</SelectField>
      <Load q={repos}>{(r) => r.items.length ? <SelectField label="Repository" name="full_name">{r.items.map((x) => <option key={x.full_name}>{x.full_name}</option>)}</SelectField> : <p>{host.kind === "github" ? "The app has no repositories yet. Add some in its GitHub settings." : "This connection can open no repository."}</p>}</Load>
      <FormError error={add.error} />
      <div className="flex flex-wrap gap-2"><Button type="submit" look="primary" busy={add.isPending} disabled={!repos.data?.items.length}>Connect repository</Button><Button onClick={() => setConnecting(true)}>Add another connection</Button></div>
    </form>
  )}</Load>;
}
function PublicRepository({ projectId, done }: { projectId: string; done: () => void }) {
  const a = useAction({ quiet: true, done: "Repository connected", onSuccess: done });
  return (
    <form className="grid gap-4" onSubmit={(e) => { e.preventDefault(); const f = new FormData(e.currentTarget); a.mutate({ path: ep.repositories(projectId), body: { provider: "git", full_name: f.get("full_name"), default_branch: f.get("default_branch") } }); }}>
      <TextField label="Address" name="full_name" type="url" required placeholder="https://github.com/team/shop.git" hint="Without a user name or token in it." error={a.error?.fields.full_name} /><TextField label="Branch" name="default_branch" required defaultValue="main" />
      <FormError error={a.error} /><Button type="submit" look="primary" busy={a.isPending}>Connect repository</Button>
    </form>
  );
}

/** GitLab and Bitbucket tell OmniQA about pushes through a webhook of the repository. GitHub uses its app. */
function Webhook({ repo }: { repo: Repository }) {
  const path = ep.repositoryWebhook(repo.id);
  const q = useGet<RepositoryWebhook>(path);
  const install = useAction<RepositoryWebhook>({ quiet: true });
  const reveal = useAction<RepositoryWebhook>({ quiet: true });
  const missing = q.error?.status === 404;
  const w = q.data;
  return (
    <div className="grid gap-4">
      {missing ? <p>No webhook is set up, so new commits do not start runs.</p> : <Load q={q}>{(h) => <>
        <Status value={h.installed ? "ready" : "blocked"} label={h.installed ? "Set up" : "Not set up at the service"} />{h.detail && <p className="text-bad">{h.detail}</p>}
        <Facts items={[["Last message", <Time value={h.last_received_at} />]]} /></>}</Load>}
      <FormError error={install.error ?? reveal.error} />
      <div className="flex flex-wrap gap-2"><Button look={w?.installed ? "plain" : "primary"} busy={install.isPending} onClick={() => install.mutate({ path })}>{w?.installed ? "Set it up again" : missing ? "Set it up" : "Try again"}</Button>
        {!w?.installed && <Button busy={reveal.isPending} onClick={() => reveal.mutate({ path: `${path}?reveal=true` })}>Add it by hand</Button>}</div>
      {reveal.data && <section className="grid gap-3 border-t border-line pt-4"><h3 className="font-medium">Add it by hand in {HOSTS[repo.provider]}</h3><CopyValue label="Address" value={reveal.data.url} /><p>Events: {reveal.data.events.map(words).join(", ")}</p>{reveal.data.secret && <SecretOnce value={reveal.data.secret} note="The secret of the webhook. Close this dialog when you have entered it." />}</section>}
    </div>
  );
}

function DeploymentTriggers({ projectId, envs, repos }: { projectId: string; envs: Environment[]; repos: Repository[] }) {
  const manage = useCan()("environments:manage");
  const q = useList<DeploymentTrigger>(ep.deploymentTriggers(projectId));
  const add = useAction<DeploymentTrigger & { secret: string }>({ quiet: true });
  const act = useAction();
  const [open, setOpen] = useState(false);
  const made = add.data;
  return (
    <Panel title="Deployment triggers" flush actions={manage && <Button disabled={!envs.length} onClick={() => { add.reset(); setOpen(true); }}>Add trigger</Button>}>
      <ListTable q={q} label="Deployment triggers" empty={<Empty title="No deployment triggers">Let your pipeline start a run after each deployment.</Empty>} columns={[
        { head: "Name", wide: true, cell: (t) => t.name }, { head: "Environment", cell: (t) => envs.find((e) => e.id === t.environment_id)?.name ?? "–" }, { head: "Address", wide: true, cell: (t) => <Code>{t.url}</Code> }, { head: "Last used", cell: (t) => <Time value={t.last_received_at} /> },
        { head: "Actions", cell: (t) => manage && <Confirm look="quiet" label="Delete" title={`Delete ${t.name}?`} text="Pipelines that call it no longer start runs." confirm="Delete trigger" onConfirm={() => act.mutate({ method: "DELETE", path: ep.deploymentTrigger(t.id) })} /> },
      ]} />
      <Dialog title="Add deployment trigger" open={open} onClose={() => { setOpen(false); add.reset(); }}>{made ? <div className="grid gap-4">
        <CopyValue label="Address" value={made.url} /><SecretOnce value={made.secret} note="Your pipeline signs its calls with this secret. Store it as a secret variable there. It is shown only now." />
        <p className="text-muted">The script omniqa-deployed.py from the OmniQA pipeline templates makes the signed call.</p></div> : (
        <form className="grid gap-4" onSubmit={(e) => { e.preventDefault(); const f = new FormData(e.currentTarget); add.mutate({ path: ep.deploymentTriggers(projectId), body: { name: f.get("name"), environment_id: f.get("environment_id"), repository_id: f.get("repository_id") || null } }); }}>
          <TextField label="Name" name="name" required maxLength={120} placeholder="Staging pipeline" /><SelectField label="Environment it deploys to" name="environment_id">{envs.map((e) => <option key={e.id} value={e.id}>{e.name}</option>)}</SelectField>
          {repos.length > 0 && <SelectField label="Report results to" name="repository_id"><option value="">Nowhere else</option>{repos.map((r) => <option key={r.id} value={r.id}>{r.full_name}</option>)}</SelectField>}
          <p className="text-muted">Runs on production still wait for an approval.</p><FormError error={add.error} /><Button type="submit" look="primary" busy={add.isPending}>Add trigger</Button>
        </form>)}</Dialog>
    </Panel>
  );
}

export function WithAgent({ children }: { children: (agents: Agent[]) => ReactNode }) {
  const agents = useAgents();
  return <Load q={{ ...agents, data: agents.isSuccess ? agents.items : undefined }}>{(a) => (a.length ? children(a) : <NeedAgent />)}</Load>;
}
function LocalFolder({ projectId, done }: { projectId: string; done: () => void }) {
  const a = useAction({ quiet: true, done: "Folder connected", onSuccess: done });
  return <WithAgent>{(agents) => (
    <form className="grid gap-4" onSubmit={(e) => { e.preventDefault(); a.mutate({ path: ep.repositories(projectId), body: { provider: "local", ...Object.fromEntries(new FormData(e.currentTarget)) } }); }}>
      <SelectField label="Local agent" name="agent_id"><AgentOptions agents={agents} /></SelectField>
      <TextField label="Folder" name="full_name" required placeholder="/home/me/shop" hint="The agent must be started with access to this folder." error={a.error?.fields.full_name} />
      <TextField label="Branch" name="default_branch" required defaultValue="main" />
      <FormError error={a.error} /><Button type="submit" look="primary" busy={a.isPending}>Connect folder</Button>
    </form>)}</WithAgent>;
}
function DesktopApp({ projectId, done }: { projectId: string; done: () => void }) {
  const a = useAction({ quiet: true, done: "Desktop application connected", onSuccess: done });
  return <WithAgent>{(agents) => (
    <form className="grid gap-4" onSubmit={(e) => { e.preventDefault(); const f = new FormData(e.currentTarget); a.mutate({ path: ep.environments(projectId), body: { name: f.get("name"), agent_id: f.get("agent_id"), allowed_apps: lines(String(f.get("apps"))) } }); }}>
      <SelectField label="Local agent" name="agent_id"><AgentOptions agents={agents} /></SelectField>
      <TextField label="Environment name" name="name" required defaultValue="Desktop" />
      <TextArea label="Applications it may control" name="apps" required mono hint="One bundle id, path or name per line. The agent never touches any other application." />
      <FormError error={a.error} /><Button type="submit" look="primary" busy={a.isPending}>Connect application</Button>
    </form>)}</WithAgent>;
}

function Accounts({ env }: { env: Environment }) {
  const can = useCan()("credentials:manage");
  const q = useList<TestAccount>(ep.accounts(env.id));
  const add = useAction({ quiet: true, done: "Test account saved" });
  const remove = useAction({ done: "Test account removed" });
  return (
    <div className="grid gap-5">
      <p className="text-muted">Add one account for each kind of user, such as customer and admin. OmniQA uses them to check who can see what. Use test accounts only. Passwords are encrypted and never shown again.</p>
      <ListTable q={q} label="Test accounts" empty={<Empty title="No test accounts">Without one, only public pages are tested.</Empty>} columns={[
        { head: "Role", cell: (x) => x.role }, { head: "Password", cell: () => "Stored" },
        { head: "Actions", cell: (x) => can && <Confirm look="quiet" label="Remove" title={`Remove the ${x.role} account?`} text="Scenarios for this role will be blocked." confirm="Remove account" onConfirm={() => remove.mutate({ method: "DELETE", path: ep.account(env.id, x.id) })} /> },
      ]} />
      {can && <form className="grid gap-4 border-t border-line pt-4" autoComplete="off" onSubmit={(e) => {
        e.preventDefault();
        const form = e.currentTarget, f = new FormData(form);
        add.mutate({ path: ep.accounts(env.id), body: { role: f.get("role"), username: f.get("username"), password: f.get("password"), login: f.get("login_url") ? { login_url: f.get("login_url") } : {} } }, { onSuccess: () => form.reset() });
      }}>
        <div className="grid gap-4 sm:grid-cols-2">
          <TextField label="Role" name="role" required placeholder="customer" error={add.error?.fields.role} /><TextField label="Sign-in page (optional)" name="login_url" placeholder="Detected automatically" />
          <TextField label="Username or email" name="username" required autoComplete="off" /><TextField label="Password" name="password" type="password" required autoComplete="new-password" />
        </div>
        <FormError error={add.error} /><div><Button type="submit" look="primary" busy={add.isPending}>Save test account</Button></div>
      </form>}
    </div>
  );
}

export function AddAgent() {
  const [open, setOpen] = useState(false);
  const a = useAction<{ token: string }>({ quiet: true });
  return (
    <>
      <Button onClick={() => { a.reset(); setOpen(true); }}>Add local agent</Button>
      <Dialog title="Add local agent" open={open} onClose={() => { setOpen(false); a.reset(); }}>
        {a.data ? <SecretOnce value={a.data.token} note="Give this token to the agent when you start it. It is shown only now." /> : (
          <form className="grid gap-4" onSubmit={(e) => { e.preventDefault(); a.mutate({ path: ep.agentRegister, body: Object.fromEntries(new FormData(e.currentTarget)) }); }}>
            <TextField label="Name" name="name" required placeholder="Office laptop" /><FormError error={a.error} /><Button type="submit" look="primary" busy={a.isPending}>Create token</Button>
          </form>)}
      </Dialog>
    </>
  );
}
