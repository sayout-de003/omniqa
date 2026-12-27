import { type FormEvent, type ReactNode, useState } from "react";
import { ep } from "../api/endpoints";
import { useAction, useCan, useGet, useList } from "../api/hooks";
import type { Agent, Environment, Integration, Page, Repository, TestAccount } from "../api/types";
import { Button, ButtonLink, Check, Code, Confirm, Dialog, Empty, FormError, ListTable, Load, PageHeader, Panel, SecretOnce, SelectField, Status, Tag, TextArea, TextField } from "../components/ui";
import { lines, words } from "../lib/format";
import { useProjectId } from "./project";

type Kind = "url" | "github" | "local" | "desktop" | "mobile";
const kinds: { key: Kind; title: string; text: string }[] = [
  { key: "url", title: "Website", text: "A hosted site, or localhost through a local agent." },
  { key: "github", title: "GitHub repository", text: "Links failures to code and allows repair proposals." },
  { key: "local", title: "Local folder", text: "Source code on a machine that runs the local agent." },
  { key: "desktop", title: "Desktop application", text: "Controlled by the local agent on your own machine." },
  { key: "mobile", title: "Mobile application", text: "Android and iOS." },
];

export function Connect() {
  const id = useProjectId();
  const can = useCan();
  const [kind, setKind] = useState<Kind | null>(null);
  const [accountsFor, setAccountsFor] = useState<Environment | null>(null);
  const envs = useList<Environment>(ep.environments(id), undefined, { every: 10_000 });
  const repos = useList<Repository>(ep.repositories(id), undefined, { every: 10_000 });
  const act = useAction();
  const allowed = (k: Kind) => can(k === "github" || k === "local" ? "integrations:manage" : "environments:manage");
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
              <Button look="quiet" onClick={() => setAccountsFor(e)}>Test accounts</Button>{can("environments:manage") && <Confirm look="quiet" label="Remove" title={`Remove ${e.name}?`} text="Its test accounts, runs and visual baselines are deleted." confirm="Remove environment" onConfirm={() => act.mutate({ method: "DELETE", path: ep.environment(e.id) })} />}</div> },
          ]} />
        </Panel>
        <Panel title="Source code" flush>
          <ListTable q={repos} label="Source code" empty={<Empty title="No source code connected">Without it, OmniQA tests from the outside only and cannot point to code.</Empty>} columns={[
            { head: "Repository", wide: true, cell: (r) => <Code>{r.full_name}</Code> }, { head: "Type", cell: (r) => words(r.provider) }, { head: "Branch", cell: (r) => <Code>{r.default_branch}</Code> },
            { head: "State", wide: true, cell: (r) => <><Status value={r.state} />{r.state_detail && <p className="text-muted">{r.state_detail}</p>}</> },
            { head: "Actions", cell: (r) => can("integrations:manage") && <div className="flex gap-1"><Button look="quiet" onClick={() => act.mutate({ path: ep.repositoryCheck(r.id) })}>Check</Button><Confirm look="quiet" label="Disconnect" title="Disconnect this source code?" text="Findings keep the code references they already have." confirm="Disconnect" onConfirm={() => act.mutate({ method: "DELETE", path: ep.repository(r.id) })} /></div> },
          ]} />
        </Panel>
      </div>
      <Dialog title={kinds.find((k) => k.key === kind)?.title ?? ""} open={kind !== null} onClose={close}>
        {kind === "url" && <Website projectId={id} done={(e) => { close(); setAccountsFor(e); }} />}
        {kind === "github" && <Github projectId={id} done={close} />}
        {kind === "local" && <LocalFolder projectId={id} done={close} />}
        {kind === "desktop" && <DesktopApp projectId={id} done={close} />}
        {kind === "mobile" && <p>Mobile testing is not available yet. You can test the mobile layout of a website: connect it as a website and OmniQA also checks it at phone width.</p>}
      </Dialog>
      <Dialog title={`Test accounts for ${accountsFor?.name ?? ""}`} open={accountsFor !== null} onClose={() => setAccountsFor(null)}>{accountsFor && <Accounts env={accountsFor} />}</Dialog>
    </>
  );
}

const NeedAgent = () => <div className="grid justify-items-start gap-3"><p>This needs a local agent. It runs on your machine and connects out to OmniQA, so you don’t open any port.</p><ButtonLink to="/settings/integrations">Add a local agent</ButtonLink></div>;
const useAgents = () => { const q = useList<Agent>(ep.agents); return { ...q, items: q.items.filter((a) => !a.revoked_at) }; };
const AgentOptions = ({ agents }: { agents: Agent[] }) => <>{agents.map((a) => <option key={a.id} value={a.id}>{a.name}</option>)}</>;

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

function Github({ projectId, done }: { projectId: string; done: () => void }) {
  const all = useList<Integration>(ep.integrations, { limit: 200 });
  const list = { ...all, items: all.items.filter((i) => i.kind === "github" && i.state === "connected") };
  const [chosen, setChosen] = useState("");
  const installation = list.items.find((i) => i.id === chosen) ?? list.items[0];
  const connect = useAction<{ url: string }>({ quiet: true, onSuccess: (r) => { if (r.url.startsWith("https://")) location.assign(r.url); } });
  const repos = useGet<Page<{ full_name: string; default_branch: string }>>(installation ? ep.githubRepositories(installation.id) : null);
  const add = useAction({ quiet: true, done: "Repository connected", onSuccess: done });
  const install = <Button look={installation ? "plain" : "primary"} busy={connect.isPending} onClick={() => connect.mutate({ path: ep.githubConnect })}>{installation ? "Add another installation" : "Install the GitHub app"}</Button>;
  if (list.isPending) return <p>Loading…</p>;
  if (!installation) return <div className="grid justify-items-start gap-3"><p>Install the OmniQA GitHub app and choose which repositories it may read. It only gets the ones you select.</p><FormError error={connect.error ?? list.error} />{install}</div>;
  return (
    <form className="grid gap-4" onSubmit={(e) => {
      e.preventDefault();
      const name = String(new FormData(e.currentTarget).get("full_name"));
      add.mutate({ path: ep.repositories(projectId), body: { provider: "github", integration_id: installation.id, full_name: name, default_branch: repos.data?.items.find((r) => r.full_name === name)?.default_branch } });
    }}>
      {list.items.length > 1 && <SelectField label="GitHub installation" value={installation.id} onChange={(e) => setChosen(e.target.value)}>{list.items.map((i) => <option key={i.id} value={i.id}>{i.name}</option>)}</SelectField>}
      <Load q={repos}>{(r) => r.items.length ? <SelectField label="Repository" name="full_name">{r.items.map((x) => <option key={x.full_name}>{x.full_name}</option>)}</SelectField> : <p>The app has no repositories yet. Add some in its GitHub settings.</p>}</Load>
      <FormError error={add.error ?? connect.error} />
      <div className="flex flex-wrap gap-2"><Button type="submit" look="primary" busy={add.isPending} disabled={!repos.data?.items.length}>Connect repository</Button>{install}</div>
    </form>
  );
}

function WithAgent({ children }: { children: (agents: Agent[]) => ReactNode }) {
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
      <Dialog title="Add local agent" open={open} onClose={() => setOpen(false)}>
        {a.data ? <SecretOnce value={a.data.token} note="Give this token to the agent when you start it. It is shown only now." /> : (
          <form className="grid gap-4" onSubmit={(e) => { e.preventDefault(); a.mutate({ path: ep.agentRegister, body: Object.fromEntries(new FormData(e.currentTarget)) }); }}>
            <TextField label="Name" name="name" required placeholder="Office laptop" /><FormError error={a.error} /><Button type="submit" look="primary" busy={a.isPending}>Create token</Button>
          </form>)}
      </Dialog>
    </>
  );
}
