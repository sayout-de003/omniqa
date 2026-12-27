import { type FormEvent, type ReactNode, useState } from "react";
import { Navigate, Outlet, type RouteObject, useSearchParams } from "react-router";
import { ep } from "../api/endpoints";
import { download, useAction, useCan, useGet, useList, useSession } from "../api/hooks";
import type { Agent, ApiKey, AuditEvent, Integration, Invitation, Invoice, Member, NotificationTarget, Organization, Page, Plan, Role, Subscription, Usage, UsageMeter, Workspace } from "../api/types";
import { useToast } from "../components/toast";
import { Button, Check, Code, Confirm, Dialog, Empty, Failed, FormError, ListTable, Load, PageHeader, Panel, SecretOnce, SelectField, Status, Table, Tabs, Tag, TextArea, TextField, Time } from "../components/ui";
import { bytes, dateTime, inr, lines, num, words } from "../lib/format";
import { AddAgent } from "./connect";

const tabs: { to: string; label: string; need?: string }[] = [
  { to: "general", label: "General" }, { to: "members", label: "Members", need: "members:read" }, { to: "roles", label: "Roles", need: "members:read" }, { to: "integrations", label: "Integrations" },
  { to: "notifications", label: "Notifications", need: "integrations:manage" }, { to: "api-keys", label: "API keys", need: "apikeys:manage" }, { to: "usage", label: "Usage and billing", need: "billing:read" }, { to: "audit", label: "Audit log", need: "audit:read" }, { to: "account", label: "Your account" },
];
function Layout() {
  const can = useCan();
  return <><PageHeader title="Organization" /><Tabs label="Organization settings" items={tabs.filter((t) => !t.need || can(t.need)).map((t) => ({ to: `/settings/${t.to}`, label: t.label }))} /><Outlet /></>;
}
export const settingsRoutes: RouteObject = {
  path: "settings", element: <Layout />, children: [
    { index: true, element: <Navigate to="general" replace /> }, { path: "general", element: <General /> }, { path: "members", element: <Members /> }, { path: "roles", element: <Roles /> }, { path: "integrations", element: <Integrations /> },
    { path: "notifications", element: <Notifications /> }, { path: "api-keys", element: <ApiKeys /> }, { path: "usage", element: <UsagePage /> }, { path: "audit", element: <Audit /> }, { path: "account", element: <Account /> },
  ],
};
const values = (e: FormEvent<HTMLFormElement>) => { e.preventDefault(); return new FormData(e.currentTarget); };

function General() {
  const { org } = useSession();
  const can = useCan();
  const toast = useToast();
  const q = useGet<Organization>(ep.org(org.id));
  const ws = useList<Workspace>(ep.workspaces);
  const save = useAction({ quiet: true, done: "Saved" });
  const addWs = useAction({ quiet: true, done: "Workspace added" });
  const remove = useAction({ quiet: true, onSuccess: () => location.assign("/") });
  const [deleting, setDeleting] = useState(false);
  return (
    <div className="grid max-w-3xl gap-4">
      <Panel title="General"><Load q={q}>{(o) => (
        <form className="grid gap-4" onSubmit={(e) => { const f = values(e); save.mutate({ method: "PATCH", path: ep.org(org.id), body: { name: f.get("name"), retention_days: Number(f.get("days")) } }); }}>
          <TextField label="Name" name="name" required maxLength={120} defaultValue={o.name} disabled={!can("org:manage")} />
          <TextField label="Keep evidence for (days)" name="days" type="number" required min={1} max={3650} defaultValue={o.retention_days} disabled={!can("org:manage")} hint="Older screenshots, videos and logs are deleted." />
          <FormError error={save.error} />{can("org:manage") && <div><Button type="submit" look="primary" busy={save.isPending}>Save</Button></div>}
        </form>)}</Load></Panel>
      <Panel title="Workspaces" flush><ListTable q={ws} label="Workspaces" empty={<Empty title="No workspaces" />} columns={[{ head: "Name", wide: true, cell: (w) => w.name }, { head: "Created", cell: (w) => <Time value={w.created_at} /> }]} />
        {can("org:manage") && <form className="flex flex-wrap items-end gap-2 border-t border-line p-4" onSubmit={(e) => { const form = e.currentTarget, f = values(e); addWs.mutate({ path: ep.workspaces, body: { name: f.get("name") } }, { onSuccess: () => form.reset() }); }}><TextField className="grow" label="New workspace" name="name" required maxLength={120} error={addWs.error?.message} /><Button type="submit" busy={addWs.isPending}>Add workspace</Button></form>}</Panel>
      {can("org:delete") && <Panel title="Export or delete"><p className="mb-3 max-w-prose">The export holds this organization’s records as one JSON object per line.</p>
        <div className="flex flex-wrap gap-2"><Button onClick={() => void download(ep.orgExport(org.id), `${org.slug}.ndjson`).catch((e: Error) => toast(e.message, "bad"))}>Export data</Button><Button look="danger" onClick={() => setDeleting(true)}>Delete organization</Button></div></Panel>}
      <Dialog title={`Delete ${org.name}?`} open={deleting} onClose={() => setDeleting(false)}>
        <form className="grid gap-4" onSubmit={(e) => { const f = values(e); remove.mutate({ method: "DELETE", path: ep.org(org.id), body: { confirm_name: f.get("name") } }); }}>
          <p>All members lose access to its projects, results and evidence. Export the data first if you need it.</p><TextField label={`Type “${org.name}” to confirm`} name="name" required autoComplete="off" /><FormError error={remove.error} /><Button type="submit" look="danger" busy={remove.isPending}>Delete organization</Button>
        </form></Dialog>
    </div>
  );
}

function Members() {
  const { org, me } = useSession();
  const manage = useCan()("members:manage");
  const members = useList<Member>(ep.members(org.id));
  const invitations = useList<Invitation>(manage ? ep.invitations(org.id) : null);
  const roleList = useList<Role>(ep.roles(org.id), { limit: 200 });
  const roles = { data: roleList.isSuccess ? roleList.items : undefined };
  const act = useAction();
  const invite = useAction<{ accept_url: string | null }>({ quiet: true });
  const [open, setOpen] = useState(false);
  const roleName = (id: string) => roles.data?.find((r) => r.id === id)?.name;
  const options = roles.data?.map((r) => <option key={r.id} value={r.id}>{words(r.name)}</option>);
  return (
    <div className="grid gap-4">
      <Panel title="Members" flush actions={manage && <Button look="primary" onClick={() => { invite.reset(); setOpen(true); }}>Invite someone</Button>}><ListTable q={members} label="Members" empty={<Empty title="No members" />} columns={[
        { head: "Name", wide: true, cell: (m) => <>{m.name || m.email}{m.name && <p className="text-muted">{m.email}</p>}</> },
        { head: "Role", cell: (m) => manage && roles.data ? <SelectInline label={`Role of ${m.name || m.email}`} value={m.role_id} disabled={act.isPending} onChange={(role_id) => act.mutate({ method: "PATCH", path: ep.member(org.id, m.id), body: { role_id } })}>{options}</SelectInline> : words(m.role) },
        { head: "Joined", cell: (m) => <Time value={m.created_at} /> },
        ...(manage ? [{ head: "Actions", cell: (m: Member) => <Confirm look="quiet" label={m.user_id === me.user.id ? "Leave" : "Remove"} title={m.user_id === me.user.id ? `Leave ${org.name}?` : `Remove ${m.name || m.email}?`} text="They lose access right away. API keys they created stop working." confirm={m.user_id === me.user.id ? "Leave" : "Remove member"} onConfirm={() => act.mutate({ method: "DELETE", path: ep.member(org.id, m.id) })} /> }] : []),
      ]} /></Panel>
      {manage && <Panel title="Open invitations" flush><ListTable q={invitations} label="Open invitations" empty={<Empty title="No open invitations" />} columns={[{ head: "Email", wide: true, cell: (i) => i.email }, { head: "Role", cell: (i) => words(roleName(i.role_id)) }, { head: "Expires", cell: (i) => dateTime(i.expires_at) },
        { head: "Actions", cell: (i) => <Confirm look="quiet" label="Withdraw" title="Withdraw this invitation?" text="Its link stops working." confirm="Withdraw" onConfirm={() => act.mutate({ method: "DELETE", path: ep.invitation(org.id, i.id) })} /> }]} /></Panel>}
      <Dialog title="Invite someone" open={open} onClose={() => setOpen(false)}>{invite.data ? (invite.data.accept_url ? <SecretOnce value={invite.data.accept_url} note="Email is not set up on this server, so pass this link on yourself. It is shown only now." /> : <p>We sent the invitation.</p>) : (
        <form className="grid gap-4" onSubmit={(e) => { const f = values(e); invite.mutate({ path: ep.invite(org.id), body: { email: f.get("email"), role_id: f.get("role_id") } }); }}>
          <TextField label="Email" name="email" type="email" required error={invite.error?.fields.email} /><SelectField label="Role" name="role_id" defaultValue={roles.data?.find((r) => r.key === "developer")?.id}>{options}</SelectField><FormError error={invite.error} /><Button type="submit" look="primary" busy={invite.isPending}>Send invitation</Button>
        </form>)}</Dialog>
    </div>
  );
}
const SelectInline = ({ label, value, onChange, disabled, children }: { label: string; value: string; onChange: (v: string) => void; disabled?: boolean; children: ReactNode }) => (
  <select aria-label={label} value={value} disabled={disabled} onChange={(e) => onChange(e.target.value)} className="min-h-8 rounded-md border border-control bg-panel px-2 pointer-coarse:min-h-10">{children}</select>
);

function Roles() {
  const { org } = useSession();
  const manage = useCan()("members:manage");
  const roles = useList<Role>(ep.roles(org.id));
  const permissions = useGet<Record<string, string>>(ep.permissions);
  const [editing, setEditing] = useState<Role | "new" | null>(null);
  const remove = useAction({ done: "Role deleted" });
  const save = useAction({ quiet: true, done: "Role saved", onSuccess: () => setEditing(null) });
  const current = editing === "new" ? null : editing;
  const edit = (r: Role | "new") => { save.reset(); setEditing(r); };
  return (
    <>
      <Panel title="Roles" flush actions={manage && <Button onClick={() => edit("new")}>Add role</Button>}><ListTable q={roles} label="Roles" empty={<Empty title="No roles" />} columns={[
        { head: "Role", cell: (r) => <>{words(r.name)} {r.built_in && <Tag>Built in</Tag>}</> }, { head: "May", wide: true, cell: (r) => <details><summary className="cursor-pointer">{num(r.permissions.length)} permissions</summary><ul className="mt-1">{r.permissions.map((p) => <li key={p}>{permissions.data?.[p] ?? p}</li>)}</ul></details> },
        { head: "Actions", cell: (r) => manage && <div className="flex gap-1"><Button look="quiet" onClick={() => edit(r)}>Edit</Button>{!r.built_in && <Confirm look="quiet" label="Delete" title={`Delete the ${r.name} role?`} text="This only works when no member has it." confirm="Delete role" onConfirm={() => remove.mutate({ method: "DELETE", path: ep.role(org.id, r.id) })} />}</div> },
      ]} /></Panel>
      <Dialog title={current ? `Edit ${words(current.name)}` : "Add role"} open={editing !== null} onClose={() => setEditing(null)}><Load q={permissions}>{(all) => (
        <form className="grid gap-4" onSubmit={(e) => { const f = values(e); save.mutate({ method: current ? "PATCH" : "POST", path: current ? ep.role(org.id, current.id) : ep.roles(org.id), body: { name: f.get("name"), permissions: f.getAll("permission") } }); }}>
          <TextField label="Name" name="name" required maxLength={80} defaultValue={current?.name} /><fieldset><legend className="font-medium">This role may</legend>{Object.entries(all).map(([k, l]) => <Check key={k} name="permission" value={k} label={l} defaultChecked={current?.permissions.includes(k)} />)}</fieldset>
          <FormError error={save.error} /><Button type="submit" look="primary" busy={save.isPending}>Save role</Button>
        </form>)}</Load></Dialog>
    </>
  );
}

const githubErrors: Record<string, string> = {
  installation_pending: "GitHub has not approved the installation yet. An owner of the GitHub organization may need to accept it.", installation_denied: "Your GitHub account cannot access that installation.", wrong_account: "Someone else started this connection. Start it again from your own account.",
};
function Integrations() {
  const can = useCan();
  const [params] = useSearchParams();
  const github = params.get("github");
  const integrations = useList<Integration>(ep.integrations);
  const agents = useList<Agent>(ep.agents, undefined, { every: 15_000 });
  const act = useAction();
  const connect = useAction<{ url: string }>({ onSuccess: (r) => { if (r.url.startsWith("https://")) location.assign(r.url); } });
  const manage = can("integrations:manage");
  return (
    <div className="grid gap-4">
      {github && <p role="status" className={`rounded-lg border p-3 ${github === "connected" ? "border-good" : "border-bad"}`}>{github === "connected" ? "GitHub is connected. You can now add its repositories to a project, under Connections." : githubErrors[params.get("reason") ?? ""] ?? "GitHub could not be connected. Try again."}</p>}
      <Panel title="GitHub" flush actions={manage && <Button busy={connect.isPending} onClick={() => connect.mutate({ path: ep.githubConnect })}>Connect GitHub</Button>}><ListTable q={integrations} label="GitHub connections" empty={<Empty title="GitHub is not connected">It lets OmniQA read the repositories you choose and report results on pull requests.</Empty>} columns={[
        { head: "Name", wide: true, cell: (i) => i.name }, { head: "State", cell: (i) => <><Status value={i.state} />{i.state_detail && <p className="text-muted">{i.state_detail}</p>}</> }, { head: "Added", cell: (i) => <Time value={i.created_at} /> },
        { head: "Actions", cell: (i) => manage && <Confirm look="quiet" label="Disconnect" title="Disconnect GitHub?" text="Its repositories can no longer be analyzed, and pull requests get no results." confirm="Disconnect" onConfirm={() => act.mutate({ method: "DELETE", path: ep.integration(i.id) })} /> },
      ]} /></Panel>
      <Panel title="Local agents" flush actions={manage && <AddAgent />}><ListTable q={agents} label="Local agents" empty={<Empty title="No local agents">An agent runs on your own machine. It reaches localhost, private networks, local folders and desktop applications.</Empty>} columns={[
        { head: "Name", cell: (a) => a.name }, { head: "State", cell: (a) => a.revoked_at ? <Status value="rejected" label="Revoked" /> : a.online ? <Status value="ready" label="Online" /> : <>Last seen <Time value={a.last_seen_at} /></> }, { head: "Version", cell: (a) => a.version || "–" }, { head: "Folders it may read", wide: true, cell: (a) => a.local_paths.length ? a.local_paths.map((p) => <div key={p}><Code>{p}</Code></div>) : "None" },
        { head: "Actions", cell: (a) => manage && !a.revoked_at && <Confirm look="quiet" label="Revoke" title={`Revoke ${a.name}?`} text="It stops working right away. To use that machine again, add a new agent." confirm="Revoke agent" onConfirm={() => act.mutate({ method: "DELETE", path: ep.agent(a.id) })} /> },
      ]} /></Panel>
    </div>
  );
}

function Notifications() {
  const q = useList<NotificationTarget>(ep.targets);
  const events = useGet<string[]>(ep.targetEvents);
  const [open, setOpen] = useState(false);
  const [kind, setKind] = useState("slack");
  const add = useAction<{ signing_secret: string | null }>({ quiet: true, onSuccess: (r) => { if (!r.signing_secret) setOpen(false); } });
  const act = useAction();
  const test = useAction({ done: "Test notification queued" });
  return (
    <>
      <Panel title="Notifications" flush actions={<Button onClick={() => { add.reset(); setOpen(true); }}>Add target</Button>}><ListTable q={q} label="Notification targets" empty={<Empty title="No notifications">Send results to Slack, email or your own webhook.</Empty>} columns={[
        { head: "Name", cell: (t) => t.name }, { head: "Sends to", cell: (t) => <>{words(t.kind)}<p className="text-muted">{t.host ?? t.recipients.join(", ")}</p></> }, { head: "Events", wide: true, cell: (t) => t.events.map((e) => (e === "*" ? "All" : words(e))).join(", ") }, { head: "State", cell: (t) => <Status value={t.state === "connected" ? "active" : "off"} /> },
        { head: "Actions", cell: (t) => <div className="flex gap-1"><Button look="quiet" disabled={t.state !== "connected"} onClick={() => test.mutate({ path: ep.targetTest(t.id) })}>Send test</Button><Button look="quiet" onClick={() => act.mutate({ method: "PATCH", path: ep.target(t.id), body: { enabled: t.state !== "connected" } })}>{t.state === "connected" ? "Turn off" : "Turn on"}</Button><Confirm look="quiet" label="Delete" title={`Delete ${t.name}?`} text="Nothing more is sent to it." confirm="Delete target" onConfirm={() => act.mutate({ method: "DELETE", path: ep.target(t.id) })} /></div> },
      ]} /></Panel>
      <Dialog title="Add notification target" open={open} onClose={() => setOpen(false)}>{add.data?.signing_secret ? <SecretOnce value={add.data.signing_secret} note="Use this secret to check the signature of each webhook. It is shown only now." /> : (
        <form className="grid gap-4" onSubmit={(e) => { const f = values(e); add.mutate({ path: ep.targets, body: { kind, name: f.get("name"), events: f.getAll("event"), ...(kind === "email" ? { recipients: lines(String(f.get("recipients"))) } : { url: f.get("url") }) } }); }}>
          <SelectField label="Type" value={kind} onChange={(e) => setKind(e.target.value)}><option value="slack">Slack</option><option value="email">Email</option><option value="webhook">Webhook</option></SelectField><TextField label="Name" name="name" required maxLength={120} />
          {kind === "email" ? <TextArea label="Recipients" name="recipients" required hint="One per line. Members of this organization only." /> : <TextField key={kind} label={kind === "slack" ? "Slack incoming webhook URL" : "Webhook URL"} name="url" type="url" required autoComplete="off" placeholder={kind === "slack" ? "https://hooks.slack.com/…" : "https://"} />}
          <Load q={events}>{(all) => <fieldset><legend className="font-medium">Send when</legend>{all.map((e) => <Check key={e} name="event" value={e} label={words(e)} defaultChecked={["run.failed", "gate.failed", "finding.critical"].includes(e)} />)}</fieldset>}</Load>
          <FormError error={add.error} /><Button type="submit" look="primary" busy={add.isPending}>Add target</Button>
        </form>)}</Dialog>
    </>
  );
}

function ApiKeys() {
  const { org } = useSession();
  const q = useList<ApiKey>(ep.apiKeys);
  const permissions = useGet<Record<string, string>>(ep.permissions);
  const [open, setOpen] = useState(false);
  const add = useAction<{ token: string }>({ quiet: true });
  const revoke = useAction({ done: "Key revoked" });
  return (
    <>
      <Panel title="API keys" flush actions={<Button onClick={() => { add.reset(); setOpen(true); }}>Create key</Button>}><ListTable q={q} label="API keys" empty={<Empty title="No API keys">Use one for your CI or scripts.</Empty>} columns={[
        { head: "Name", cell: (k) => k.name }, { head: "Ends in", cell: (k) => <Code>…{k.token_hint}</Code> }, { head: "May", wide: true, cell: (k) => k.scopes.map((s) => permissions.data?.[s] ?? s).join(", ") }, { head: "Last used", cell: (k) => <Time value={k.last_used_at} /> }, { head: "Expires", cell: (k) => (k.expires_at ? dateTime(k.expires_at) : "Never") },
        { head: "Actions", cell: (k) => k.revoked_at ? <Tag>Revoked</Tag> : <Confirm look="quiet" label="Revoke" title={`Revoke ${k.name}?`} text="Anything that uses it stops working right away." confirm="Revoke key" onConfirm={() => revoke.mutate({ method: "DELETE", path: ep.apiKey(k.id) })} /> },
      ]} /></Panel>
      <Dialog title="Create API key" open={open} onClose={() => setOpen(false)}>{add.data ? <SecretOnce value={add.data.token} note="Copy this key now. It is shown only once." /> : (
        <form className="grid gap-4" onSubmit={(e) => { const f = values(e); add.mutate({ path: ep.apiKeys, body: { name: f.get("name"), scopes: f.getAll("scope"), expires_in_days: f.get("days") ? Number(f.get("days")) : null } }); }}>
          <TextField label="Name" name="name" required maxLength={80} placeholder="GitHub Actions" /><SelectField label="Expires" name="days" defaultValue="90"><option value="30">In 30 days</option><option value="90">In 90 days</option><option value="365">In a year</option><option value="">Never</option></SelectField>
          <fieldset><legend className="font-medium">It may</legend>{org.permissions.map((p) => <Check key={p} name="scope" value={p} label={permissions.data?.[p] ?? p} defaultChecked={["projects:read", "runs:execute", "reports:read"].includes(p)} />)}</fieldset><FormError error={add.error} /><Button type="submit" look="primary" busy={add.isPending}>Create key</Button>
        </form>)}</Dialog>
    </>
  );
}

const amount = (m: string, v: number) => (m.endsWith("bytes") ? bytes(v) : m.endsWith("seconds") ? `${num(Math.round(v / 6) / 10)} min` : num(Math.round(v)));
const meterName = (m: string) => words(m.replace(/_(seconds|bytes)$/, "")).replace("Llm", "AI").replace("Api", "API");
export function UsageMeters({ usage }: { usage: Usage }) {
  return <ul className="grid gap-3">{usage.meters.map((m) => <Meter key={m.meter} m={m} />)}</ul>;
}
function Meter({ m }: { m: UsageMeter }) {
  const share = m.limit ? Math.min(100, (m.used / m.limit) * 100) : null;
  const over = m.limit !== null && m.used >= m.limit;
  return (
    <li><p className="flex flex-wrap justify-between gap-x-4"><span>{meterName(m.meter)}{over && <span className="text-bad"> (allowance used up)</span>}</span><span className="tabular-nums">{amount(m.meter, m.used)} {m.limit === null ? "(no limit)" : `of ${amount(m.meter, m.limit)}`}</span></p>
      {share !== null && <div aria-hidden="true" className="mt-1 h-1.5 overflow-hidden rounded-full bg-raised"><div className="h-full rounded-full" style={{ width: `${share}%`, background: over ? "var(--mark-bad)" : "var(--accent)" }} /></div>}</li>
  );
}
function UsagePage() {
  const manage = useCan()("billing:manage");
  const usage = useGet<Usage>(ep.usage);
  const sub = useGet<Subscription>(ep.subscription);
  const plans = useGet<Page<Plan>>(ep.plans);
  const invoices = useList<Invoice>(ep.invoices);
  const change = useAction({ done: "Plan changed" });
  const cap = useAction({ quiet: true, done: "Spending limit saved" });
  const limit = (v: number | null | undefined) => (v == null ? "No limit" : num(v));
  return (
    <div className="grid gap-4 xl:grid-cols-2">
      <Panel title="Usage this period"><Load q={usage}>{(u) => <div className="grid gap-4"><UsageMeters usage={u} /><p>From {dateTime(u.period_start)} to {dateTime(u.period_end)}. Extra usage so far: {inr(u.overage_inr * 100)}, before tax.</p><p className="text-muted">{Object.entries(u.counts).map(([k, n]) => `${words(k)}: ${num(n)} of ${limit(u.count_limits[k])}`).join(" · ")}</p></div>}</Load></Panel>
      <Panel title="Spending limit"><Load q={sub}>{(s) => (
        <form className="grid gap-4" onSubmit={(e) => { const f = values(e); cap.mutate({ method: "PUT", path: ep.spendingCap, body: { spending_cap_inr: f.get("cap") ? Number(f.get("cap")) : null } }); }}>
          <TextField label="Most to spend on extra usage each month (₹)" name="cap" type="number" min={0} step={1} defaultValue={s.spending_cap_inr ?? ""} disabled={!manage} hint="Leave empty to stop when the plan’s allowance is used up." /><FormError error={cap.error} />{manage && <div><Button type="submit" busy={cap.isPending}>Save limit</Button></div>}
        </form>)}</Load></Panel>
      <Panel title="Plan" flush className="xl:col-span-2">{plans.data && sub.data ? <Table label="Plans" rows={plans.data.items.map((p) => ({ ...p, id: p.key }))} columns={[
        { head: "Plan", cell: (p) => <>{p.name} {p.key === sub.data?.plan && <Tag>Your plan</Tag>}</> }, { head: "Per month, before tax", right: true, cell: (p) => (p.price_inr === null ? "By contract" : inr(p.price_inr * 100)) }, { head: "Projects", right: true, cell: (p) => limit(p.limits.projects) }, { head: "Members", right: true, cell: (p) => limit(p.limits.members) }, { head: "Local agents", right: true, cell: (p) => limit(p.limits.local_agents) }, { head: "Runs at once", right: true, cell: (p) => limit(p.limits.concurrent_runs) },
        { head: "Actions", cell: (p) => manage && p.key !== sub.data?.plan && p.price_inr !== null && <Confirm look="quiet" label="Choose" title={`Change to ${p.name}?`} text="The new limits apply right away." confirm="Change plan" onConfirm={() => change.mutate({ path: ep.plan, body: { plan: p.key } })} /> },
      ]} /> : plans.error || sub.error ? <Failed error={(plans.error ?? sub.error)!} /> : <p className="p-4">Loading…</p>}</Panel>
      <Panel title="Invoices" flush className="xl:col-span-2"><ListTable q={invoices} label="Invoices" empty={<Empty title="No invoices yet" />} columns={[{ head: "Period", cell: (i) => `${dateTime(i.period_start)} to ${dateTime(i.period_end)}` }, { head: "Amount", right: true, cell: (i) => inr(i.amount_paise) }, { head: "Status", cell: (i) => words(i.status) }]} /></Panel>
    </div>
  );
}

function Audit() {
  const { org } = useSession();
  const [f, setF] = useState({ action: "", target_id: "" });
  const q = useList<AuditEvent>(ep.audit(org.id), f);
  const toast = useToast();
  return (
    <Panel title="Audit log" flush actions={<Button onClick={() => void download(ep.auditExport(org.id), "audit-events.csv", f).catch((e: Error) => toast(e.message, "bad"))}>Export as CSV</Button>}>
      <div className="grid gap-3 border-b border-line p-4 sm:grid-cols-2"><TextField label="Action starts with" value={f.action} placeholder="member." onChange={(e) => setF({ ...f, action: e.target.value })} /><TextField label="Item id" value={f.target_id} onChange={(e) => setF({ ...f, target_id: e.target.value })} /></div>
      <ListTable q={q} label="Audit log" empty={<Empty title="Nothing matches" />} columns={[
        { head: "When", cell: (e) => dateTime(e.created_at) }, { head: "Action", cell: (e) => <Code>{e.action}</Code> }, { head: "By", cell: (e) => <>{words(e.actor_type)}<br /><Code>{e.actor_id}</Code></> }, { head: "Item", cell: (e) => <>{words(e.target_type)}<br /><Code>{e.target_id}</Code></> }, { head: "Address", cell: (e) => e.ip || "–" },
        { head: "Details", wide: true, cell: (e) => Object.keys(e.data).length > 0 && <details><summary className="cursor-pointer">Show</summary><Code>{JSON.stringify(e.data)}</Code></details> },
      ]} />
    </Panel>
  );
}

function Account() {
  const { me } = useSession();
  const name = useAction({ quiet: true, done: "Name saved" });
  const password = useAction({ quiet: true, done: "Password changed. Other devices are signed out." });
  return (
    <div className="grid max-w-xl gap-4">
      <Panel title="Your name"><form className="grid gap-4" onSubmit={(e) => { const f = values(e); name.mutate({ method: "PATCH", path: ep.me, body: { name: f.get("name") } }); }}><TextField label="Name" name="name" autoComplete="name" maxLength={120} defaultValue={me.user.name} hint={`Signed in as ${me.user.email}`} /><FormError error={name.error} /><div><Button type="submit" busy={name.isPending}>Save name</Button></div></form></Panel>
      <Panel title="Password"><form className="grid gap-4" onSubmit={(e) => { const form = e.currentTarget, f = values(e); password.mutate({ path: ep.changePassword, body: Object.fromEntries(f) }, { onSuccess: () => form.reset() }); }}>
        <TextField label="Current password" name="current_password" type="password" autoComplete="current-password" required /><TextField label="New password" name="new_password" type="password" autoComplete="new-password" required minLength={12} hint="At least 12 characters." /><FormError error={password.error} /><div><Button type="submit" busy={password.isPending}>Change password</Button></div>
      </form></Panel>
    </div>
  );
}
