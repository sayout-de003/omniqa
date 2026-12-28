import { type FormEvent, type ReactNode, useState } from "react";
import { Navigate, Outlet, type RouteObject } from "react-router";
import { ep } from "../api/endpoints";
import { download, useAction, useCan, useGet, useList, useSession } from "../api/hooks";
import type { ApiKey, AuditEvent, Invitation, Member, Organization, Role, Workspace } from "../api/types";
import { useToast } from "../components/toast";
import { Button, Check, Code, Confirm, Dialog, Empty, FormError, ListTable, Load, PageHeader, Panel, SecretOnce, SelectField, Tabs, Tag, TextField, Time } from "../components/ui";
import { dateTime, num, words } from "../lib/format";
import { UsagePage } from "./billing";
import { Integrations } from "./integrations";
import { Notifications } from "./notifications";
import { CompanySignInSettings, Policies, Provisioning } from "./organization";
import { Devices, ownsAccount, SecondFactors } from "./security";

const tabs: { to: string; label: string; need?: string }[] = [
  { to: "general", label: "General" }, { to: "members", label: "Members", need: "members:read" }, { to: "roles", label: "Roles", need: "members:read" }, { to: "organization", label: "Company sign-in", need: "org:manage" }, { to: "provisioning", label: "Provisioning", need: "org:manage" }, { to: "policies", label: "Rules" }, { to: "integrations", label: "Integrations" },
  { to: "notifications", label: "Notifications", need: "integrations:manage" }, { to: "api-keys", label: "API keys", need: "apikeys:manage" }, { to: "usage", label: "Usage and billing", need: "billing:read" }, { to: "audit", label: "Audit log", need: "audit:read" }, { to: "account", label: "Your account" },
];
function Layout() {
  const can = useCan();
  return <><PageHeader title="Organization" /><Tabs label="Organization settings" items={tabs.filter((t) => !t.need || can(t.need)).map((t) => ({ to: `/settings/${t.to}`, label: t.label }))} /><Outlet /></>;
}
export const settingsRoutes: RouteObject = {
  path: "settings", element: <Layout />, children: [
    { index: true, element: <Navigate to="general" replace /> }, { path: "general", element: <General /> }, { path: "members", element: <Members /> }, { path: "roles", element: <Roles /> }, { path: "integrations", element: <Integrations /> },
    { path: "organization", element: <CompanySignInSettings /> }, { path: "provisioning", element: <Provisioning /> }, { path: "policies", element: <Policies /> },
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
  const end = useAction({ done: "Signed out" });
  const reset = useAction({ done: "Second step reset. They got an email about it." });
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
        ...(manage ? [{ head: "Actions", cell: (m: Member) => <div className="flex gap-1"><Confirm look="quiet" label={m.user_id === me.user.id ? "Leave" : "Remove"} title={m.user_id === me.user.id ? `Leave ${org.name}?` : `Remove ${m.name || m.email}?`} text="They lose access right away. API keys they created stop working." confirm={m.user_id === me.user.id ? "Leave" : "Remove member"} onConfirm={() => act.mutate({ method: "DELETE", path: ep.member(org.id, m.id) })} />{m.user_id !== me.user.id && <>
          <Confirm look="quiet" label="Sign out" title={`Sign ${m.name || m.email} out?`} text="They have to sign in again. If their account also belongs to another organization, only their company sign-in here ends." confirm="Sign out" onConfirm={() => end.mutate({ path: ep.memberSessionsEnd(org.id, m.id) })} />
          <Confirm look="quiet" label="Reset second step" title={`Reset the second step of ${m.name || m.email}?`} text="For someone who lost their phone and recovery codes. Their authenticator app, passkeys and recovery codes stop working, and they are signed out everywhere. Make sure that it is really them who asks." confirm="Reset" onConfirm={() => reset.mutate({ path: ep.memberMfaReset(org.id, m.id) })} /></>}</div> }] : []),
      ]} /></Panel>
      {manage && <Panel title="Open invitations" flush><ListTable q={invitations} label="Open invitations" empty={<Empty title="No open invitations" />} columns={[{ head: "Email", wide: true, cell: (i) => i.email }, { head: "Role", cell: (i) => words(roleName(i.role_id)) }, { head: "Expires", cell: (i) => dateTime(i.expires_at) },
        { head: "Actions", cell: (i) => <Confirm look="quiet" label="Withdraw" title="Withdraw this invitation?" text="Its link stops working." confirm="Withdraw" onConfirm={() => act.mutate({ method: "DELETE", path: ep.invitation(org.id, i.id) })} /> }]} /></Panel>}
      <Dialog title="Invite someone" open={open} onClose={() => { setOpen(false); invite.reset(); }}>{invite.data ? (invite.data.accept_url ? <SecretOnce value={invite.data.accept_url} note="Email is not set up on this server, so pass this link on yourself. It is shown only now." /> : <p>We sent the invitation.</p>) : (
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
      <Dialog title="Create API key" open={open} onClose={() => { setOpen(false); add.reset(); }}>{add.data ? <SecretOnce value={add.data.token} note="Copy this key now. It is shown only once." /> : (
        <form className="grid gap-4" onSubmit={(e) => { const f = values(e); add.mutate({ path: ep.apiKeys, body: { name: f.get("name"), scopes: f.getAll("scope"), expires_in_days: f.get("days") ? Number(f.get("days")) : null } }); }}>
          <TextField label="Name" name="name" required maxLength={80} placeholder="GitHub Actions" /><SelectField label="Expires" name="days" defaultValue="90"><option value="30">In 30 days</option><option value="90">In 90 days</option><option value="365">In a year</option><option value="">Never</option></SelectField>
          <fieldset><legend className="font-medium">It may</legend>{org.permissions.map((p) => <Check key={p} name="scope" value={p} label={permissions.data?.[p] ?? p} defaultChecked={["projects:read", "runs:execute", "reports:read"].includes(p)} />)}</fieldset><FormError error={add.error} /><Button type="submit" look="primary" busy={add.isPending}>Create key</Button>
        </form>)}</Dialog>
    </>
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
  if (!ownsAccount(me)) return <Panel title="Your account"><p className="max-w-prose">You signed in as {me.user.email} through your organization, so its sign-in page protects your access here. To change your name, password or two-step sign-in, sign in to OmniQA with your password.</p></Panel>;
  return (
    <div className="grid max-w-3xl gap-4">
      <Panel title="Your name"><form className="grid gap-4" onSubmit={(e) => { const f = values(e); name.mutate({ method: "PATCH", path: ep.me, body: { name: f.get("name") } }); }}><TextField label="Name" name="name" autoComplete="name" maxLength={120} defaultValue={me.user.name} hint={`Signed in as ${me.user.email}`} /><FormError error={name.error} /><div><Button type="submit" busy={name.isPending}>Save name</Button></div></form></Panel>
      <Panel title="Password"><form className="grid gap-4" onSubmit={(e) => { const form = e.currentTarget, f = values(e); password.mutate({ path: ep.changePassword, body: Object.fromEntries(f) }, { onSuccess: () => form.reset() }); }}>
        <TextField label="Current password" name="current_password" type="password" autoComplete="current-password" required /><TextField label="New password" name="new_password" type="password" autoComplete="new-password" required minLength={12} hint="At least 12 characters." /><FormError error={password.error} /><div><Button type="submit" busy={password.isPending}>Change password</Button></div>
      </form></Panel>
      <SecondFactors /><Devices />
    </div>
  );
}
