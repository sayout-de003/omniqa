import { type FormEvent, type ReactNode, useState } from "react";
import { useSearchParams } from "react-router";
import { ep } from "../api/endpoints";
import { useAction, useCan, useCanEverything, useGet, useList, useSession } from "../api/hooks";
import type { Domain, EncryptionKey, Policies as PoliciesData, Role, Scim, ScimGroup, SsoConnection, SsoIdentity } from "../api/types";
import { Button, Check, Code, Confirm, CopyValue, Dialog, Empty, Facts, FormError, ListTable, Load, Note, Panel, Pre, SecretOnce, SelectField, Status, Table, TextArea, TextField, Time } from "../components/ui";
import { dateTime, lines, num, plural, words } from "../lib/format";
import { leave } from "../lib/leave";

const read = (e: FormEvent<HTMLFormElement>) => { e.preventDefault(); return new FormData(e.currentTarget); };
const text = (f: FormData, k: string) => String(f.get(k) ?? "").trim();
const OwnersOnly = () => <Note>Only someone with every permission, such as an owner, can change this. Whoever controls sign-in can become any member.</Note>;

/** Roles that new people can get. Nobody starts as an owner. */
function useStartingRoles() {
  const { org } = useSession();
  const can = useCan();
  return useList<Role>(can("members:read") ? ep.roles(org.id) : null, { limit: 200 }).items.filter((r) => r.key !== "owner");
}

// ------------------------------------------------------------------ company sign-in
export function CompanySignInSettings() {
  const { org } = useSession();
  const owner = useCanEverything();
  const [params] = useSearchParams();
  const roles = useStartingRoles();
  const domains = useList<Domain>(ep.domains(org.id));
  const connections = useList<SsoConnection>(ep.ssoConnections(org.id));
  const act = useAction();
  const verify = useAction({ done: "Domain confirmed" });
  const [adding, setAdding] = useState<"domain" | "connection" | null>(null);
  const [record, setRecord] = useState<Domain | null>(null);
  const [open, setOpen] = useState<string | null>(null);
  const shown = connections.items.find((c) => c.id === open);
  const roleName = (id: string) => words(roles.find((r) => r.id === id)?.name);
  return (
    <div className="grid gap-4">
      {params.get("sso_test") === "ok" && <p role="status" className="rounded-lg border border-good bg-panel p-3">The test worked. You can now turn on the connection.</p>}
      {params.get("sso_test") === "failed" && <p role="alert" className="rounded-lg border border-bad bg-panel p-3">The test did not work. The reason is shown at the connection below.</p>}
      {owner === false && <OwnersOnly />}
      <Panel title="Email domains" flush actions={owner && <Button onClick={() => setAdding("domain")}>Add domain</Button>}>
        <ListTable q={domains} label="Email domains" empty={<Empty title="No domains">Add the part after the @ of your email addresses. You show that it is yours with a DNS record.</Empty>} columns={[
          { head: "Domain", wide: true, cell: (d) => d.domain }, { head: "State", cell: (d) => (d.verified_at ? <Status value="verified" label="Confirmed" /> : <Status value="blocked" label="Waiting for the DNS record" />) },
          { head: "Actions", cell: (d) => <div className="flex gap-1"><Button look="quiet" onClick={() => setRecord(d)}>DNS record</Button>
            {owner && !d.verified_at && <Button look="quiet" busy={verify.isPending && verify.variables?.path === ep.domainVerify(org.id, d.id)} onClick={() => verify.mutate({ path: ep.domainVerify(org.id, d.id) })}>Check now</Button>}
            {owner && <Confirm look="quiet" label="Remove" title={`Remove ${d.domain}?`} text="People who already use the company sign-in can go on. New people from this domain cannot join through it." confirm="Remove domain" onConfirm={() => act.mutate({ method: "DELETE", path: ep.domain(org.id, d.id) })} />}</div> },
        ]} /></Panel>
      <Panel title="Connections" flush actions={owner && <Button onClick={() => setAdding("connection")}>Add connection</Button>}>
        <ListTable q={connections} label="Sign-in connections" empty={<Empty title="No connection">Connect Okta, Microsoft Entra ID, Google Workspace or another provider, so that people sign in with their company account.</Empty>} columns={[
          { head: "Name", wide: true, cell: (c) => <><button className="text-left text-accent underline underline-offset-2" onClick={() => setOpen(c.id)}>{c.name}</button>{c.last_error && <p className="text-bad">Last problem: {c.last_error}</p>}</> },
          { head: "Type", cell: (c) => (c.protocol === "oidc" ? "OpenID Connect" : "SAML") }, { head: "State", cell: (c) => <Status value={c.enabled ? "active" : "off"} label={c.enabled ? "On" : "Off"} /> },
          { head: "Tested", cell: (c) => (c.tested_at ? <Time value={c.tested_at} /> : "Not yet") }, { head: "New people get", cell: (c) => (c.jit ? roleName(c.default_role_id) : "Nothing: they need an invitation") },
        ]} /></Panel>
      <Dialog title="Add domain" open={adding === "domain"} onClose={() => setAdding(null)}><AddDomain done={(d) => { setAdding(null); setRecord(d); }} /></Dialog>
      <Dialog title="Add connection" open={adding === "connection"} onClose={() => setAdding(null)}><AddConnection roles={roles} done={(c) => { setAdding(null); setOpen(c.id); }} /></Dialog>
      <Dialog title={`DNS record for ${record?.domain ?? ""}`} open={record !== null} onClose={() => setRecord(null)}>{record && <div className="grid gap-4">
        <p>Create this record where you manage {record.domain}. It can take some hours until it is visible everywhere. Then choose “Check now”.</p>
        <Facts items={[["Type", "TXT"]]} /><CopyValue label="Name" value={record.txt_name} /><CopyValue label="Value" value={record.txt_value} /></div>}</Dialog>
      <Dialog title={shown?.name ?? ""} open={!!shown} onClose={() => setOpen(null)}>{shown && <Connection key={shown.id} c={shown} roles={roles} owner={owner} gone={() => setOpen(null)} />}</Dialog>
    </div>
  );
}

function AddDomain({ done }: { done: (d: Domain) => void }) {
  const { org } = useSession();
  const a = useAction<Domain>({ quiet: true, onSuccess: done });
  return <form className="grid gap-4" onSubmit={(e) => a.mutate({ path: ep.domains(org.id), body: { domain: text(read(e), "domain") } })}><TextField label="Domain" name="domain" required placeholder="example.com" autoCapitalize="none" spellCheck={false} error={a.error?.fields.domain} /><FormError error={a.error} /><Button type="submit" look="primary" busy={a.isPending}>Add domain</Button></form>;
}

const RoleSelect = ({ roles, value }: { roles: Role[]; value?: string }) => (
  <SelectField label="Role for new people" name="default_role_id" required defaultValue={value ?? roles.find((r) => r.key === "viewer")?.id}>{roles.map((r) => <option key={r.id} value={r.id}>{words(r.name)}</option>)}</SelectField>
);
const Trust = (p: { defaultChecked?: boolean }) => <Check name="trust" label="Accept email addresses that the provider does not mark as confirmed" hint="Microsoft Entra ID needs this. Only choose it when nobody but your administrators can change email addresses there." {...p} />;

function AddConnection({ roles, done }: { roles: Role[]; done: (c: SsoConnection) => void }) {
  const { org } = useSession();
  const [type, setType] = useState("oidc");
  const [byHand, setByHand] = useState(false);
  const a = useAction<SsoConnection>({ quiet: true, onSuccess: done });
  const submit = (e: FormEvent<HTMLFormElement>) => {
    const f = read(e);
    a.mutate({ path: ep.ssoConnections(org.id), body: {
      name: text(f, "name"), default_role_id: f.get("default_role_id"), jit: f.has("jit"),
      ...(type === "oidc" ? { oidc: { issuer: text(f, "issuer"), client_id: text(f, "client_id"), client_secret: f.get("client_secret"), trust_unverified_email: f.has("trust") } }
        : { saml: { ...(byHand ? { entity_id: text(f, "entity_id"), sso_url: text(f, "sso_url"), certificates: [text(f, "certificate")] } : { metadata_xml: f.get("metadata_xml") }), email_attribute: text(f, "email_attribute") || null } }),
    } });
  };
  return (
    <form className="grid gap-4" autoComplete="off" onSubmit={submit}>
      <SelectField label="Type" value={type} onChange={(e) => setType(e.target.value)}><option value="oidc">OpenID Connect</option><option value="saml">SAML 2.0</option></SelectField>
      <TextField label="Name" name="name" required maxLength={80} placeholder="Okta" />
      {type === "oidc" ? <>
        <TextField label="Issuer" name="issuer" type="url" required placeholder="https://" hint="Exactly as your provider writes it." error={a.error?.fields.issuer} />
        <TextField label="Client id" name="client_id" required /><TextField label="Client secret" name="client_secret" type="password" required autoComplete="new-password" hint="Stored encrypted and never shown again." /><Trust />
      </> : <>
        <Check checked={byHand} onChange={(e) => setByHand(e.target.checked)} label="Enter the values by hand instead of a metadata file" />
        {byHand ? <><TextField label="Entity id of the provider" name="entity_id" required /><TextField label="Sign-in address (HTTP-Redirect)" name="sso_url" type="url" required placeholder="https://" /><TextArea label="Certificate" name="certificate" mono required rows={5} /></>
          : <TextArea label="Metadata (XML)" name="metadata_xml" mono required rows={6} hint="Copy it from your provider." />}
        <TextField label="Name of the email attribute (optional)" name="email_attribute" />
      </>}
      <RoleSelect key={roles.length} roles={roles} /><Check name="jit" defaultChecked label="Add people from the confirmed domains when they first sign in" />
      <FormError error={a.error} /><Button type="submit" look="primary" busy={a.isPending}>Add connection</Button>
    </form>
  );
}

const setupNames: Record<string, string> = { redirect_uri: "Redirect address", entity_id: "Entity id (audience)", acs_url: "Reply address (ACS)", metadata_url: "Metadata address" };
function Connection({ c, roles, owner, gone }: { c: SsoConnection; roles: Role[]; owner: boolean | undefined; gone: () => void }) {
  const { org } = useSession();
  const path = ep.ssoConnection(org.id, c.id);
  const test = useAction<{ redirect_url: string }>({ quiet: true, onSuccess: (r) => leave(r.redirect_url) });
  const toggle = useAction({ quiet: true });
  const save = useAction({ quiet: true, done: "Connection saved" });
  const remove = useAction({ quiet: true, onSuccess: gone });
  const unlink = useAction({ quiet: true });
  const people = useList<SsoIdentity>(ep.ssoIdentities(org.id, c.id));
  const oidc = c.protocol === "oidc";
  return (
    <div className="grid gap-6">
      <section className="grid gap-3"><h3 className="font-medium">1. Enter these at your provider</h3>{Object.entries(c.setup).map(([k, v]) => <CopyValue key={k} label={setupNames[k] ?? words(k)} value={v} />)}</section>
      <section className="grid gap-3"><h3 className="font-medium">2. Test it, then turn it on</h3>
        <p>{c.tested_at ? <>The last test worked <Time value={c.tested_at} />.</> : "The test is a whole sign-in with your own company account. Nobody else notices it."}</p>
        {c.last_error && <p className="text-bad">Last problem: {c.last_error}</p>}
        <FormError error={test.error ?? toggle.error} />
        {owner && <div className="flex flex-wrap gap-2"><Button busy={test.isPending} onClick={() => test.mutate({ path: ep.ssoTest(org.id, c.id) })}>Test sign-in</Button>
          <Button look={c.enabled ? "plain" : "primary"} disabled={!c.enabled && !c.tested_at} busy={toggle.isPending} onClick={() => toggle.mutate({ method: "PATCH", path, body: { enabled: !c.enabled } })}>{c.enabled ? "Turn off" : "Turn on"}</Button></div>}</section>
      <section className="grid gap-3"><h3 className="font-medium">Settings</h3>
        <Facts items={[[oidc ? "Issuer" : "Provider", <Code>{c.issuer}</Code>], ...(oidc ? [["Client id", <Code>{c.config.client_id}</Code>] as [string, ReactNode]] : [["Certificate until", dateTime(c.config.certificate_expires_at)] as [string, ReactNode]])]} />
        {owner && <form className="grid gap-4" autoComplete="off" onSubmit={(e) => {
          const f = read(e), secret = text(f, "client_secret"), certificate = text(f, "certificate");
          save.mutate({ method: "PATCH", path, body: { name: text(f, "name"), default_role_id: f.get("default_role_id"), jit: f.has("jit"),
            ...(oidc ? { trust_unverified_email: f.has("trust"), ...(secret && { client_secret: secret }) } : { sso_url: text(f, "sso_url"), email_attribute: text(f, "email_attribute") || null, ...(certificate && { certificates: [certificate] }) }) } });
        }}>
          <TextField label="Name" name="name" required maxLength={80} defaultValue={c.name} />
          {oidc ? <><TextField label="New client secret (optional)" name="client_secret" type="password" autoComplete="new-password" hint="Leave empty to keep the current one." /><Trust defaultChecked={c.config.trust_unverified_email} /></>
            : <><TextField label="Sign-in address" name="sso_url" type="url" required defaultValue={c.config.sso_url} /><TextArea label="New certificate (optional)" name="certificate" mono hint="Replaces the current one. Leave empty to keep it." /><TextField label="Name of the email attribute (optional)" name="email_attribute" defaultValue={c.config.email_attribute ?? ""} /></>}
          <RoleSelect key={roles.length} roles={roles} value={c.default_role_id} /><Check name="jit" defaultChecked={c.jit} label="Add people from the confirmed domains when they first sign in" />
          <FormError error={save.error} /><div><Button type="submit" busy={save.isPending}>Save settings</Button></div>
        </form>}</section>
      <section className="grid gap-2"><h3 className="font-medium">People who use it</h3><FormError error={unlink.error} />
        <ListTable q={people} label="People who use it" empty={<Empty title="Nobody yet" />} columns={[{ head: "Email", wide: true, cell: (i) => <>{i.email}<br /><Code>{i.subject}</Code></> }, { head: "Last sign-in", cell: (i) => <Time value={i.last_login_at} /> },
          { head: "Actions", cell: (i) => owner && <Confirm look="quiet" label="Unlink" title={`Unlink ${i.email}?`} text="Use this when the person got a new account at your provider. The next sign-in links it again by email address." confirm="Unlink" onConfirm={() => unlink.mutate({ method: "DELETE", path: ep.ssoIdentity(org.id, c.id, i.id) })} /> }]} /></section>
      {owner && <div className="grid gap-2 border-t border-line pt-4"><FormError error={remove.error} /><div><Confirm label="Delete connection" title={`Delete ${c.name}?`} text="People can no longer sign in through it. Their accounts and results stay." confirm="Delete connection" busy={remove.isPending} onConfirm={() => remove.mutate({ method: "DELETE", path })} /></div></div>}
    </div>
  );
}

// ------------------------------------------------------------------ provisioning
export function Provisioning() {
  const { org } = useSession();
  const owner = useCanEverything();
  const roles = useStartingRoles();
  const q = useGet<Scim>(ep.scim(org.id));
  const groups = useList<ScimGroup>(ep.scimGroups(org.id));
  const [open, setOpen] = useState(false);
  const add = useAction<{ token: string }>({ quiet: true });
  const act = useAction();
  const map = useAction({ done: "Role saved" });
  return (
    <div className="grid gap-4">
      {owner === false && <OwnersOnly />}
      <Panel title="Provisioning"><Load q={q}>{(s) => <div className="grid gap-4">
        <p className="max-w-prose">Your identity provider can add and remove people here on its own (SCIM 2.0). It manages {plural(s.active_users, "active person", "active people")} and {plural(s.groups, "group")} now.</p>
        <CopyValue label="Address for your provider" value={s.base_url} /></div>}</Load></Panel>
      <Panel title="Tokens" flush actions={owner && <Button disabled={(q.data?.tokens.length ?? 0) >= 2} onClick={() => { add.reset(); setOpen(true); }}>Create token</Button>}><Load q={q}>{(s) => s.tokens.length ? <Table label="Tokens" rows={s.tokens} columns={[
        { head: "Ends in", cell: (t) => <Code>…{t.token_hint}</Code> }, { head: "Created", cell: (t) => <Time value={t.created_at} /> }, { head: "Last used", cell: (t) => <Time value={t.last_used_at} /> },
        { head: "Actions", cell: (t) => <Confirm look="quiet" label="Revoke" title="Revoke this token?" text="Your provider can no longer change people here with it." confirm="Revoke token" onConfirm={() => act.mutate({ method: "DELETE", path: ep.scimToken(org.id, t.id) })} /> },
      ]} /> : <Empty title="No tokens">Create one and enter it at your provider. Two can work at the same time, so you can replace one without a gap.</Empty>}</Load></Panel>
      <Panel title="Groups and roles" flush><ListTable q={groups} label="Groups and roles" empty={<Empty title="No groups yet">They appear here after your provider sends them.</Empty>} columns={[
        { head: "Group", wide: true, cell: (g) => g.name }, { head: "People", right: true, cell: (g) => num(g.members) },
        { head: "Role in OmniQA", cell: (g) => owner ? <select aria-label={`Role of ${g.name}`} value={g.role_id ?? ""} disabled={map.isPending} onChange={(e) => map.mutate({ method: "PUT", path: ep.scimGroupRole(org.id, g.id), body: { role_id: e.target.value || null } })} className="min-h-8 rounded-md border border-control bg-panel px-2 pointer-coarse:min-h-10"><option value="">None</option>{roles.map((r) => <option key={r.id} value={r.id}>{words(r.name)}</option>)}</select> : g.role_name ? words(g.role_name) : "None" },
      ]} /></Panel>
      <Dialog title="Create token" open={open} onClose={() => { setOpen(false); add.reset(); }}>{add.data ? <SecretOnce value={add.data.token} note="Enter this token at your identity provider. It is shown only now." /> : <div className="grid gap-4"><p>With this token, your provider can add, change and remove people in {org.name}.</p><FormError error={add.error} /><Button look="primary" busy={add.isPending} onClick={() => add.mutate({ path: ep.scimTokens(org.id) })}>Create token</Button></div>}</Dialog>
    </div>
  );
}

// ------------------------------------------------------------------ rules
export function Policies() {
  const { org } = useSession();
  const can = useCan()("org:manage");
  const q = useGet<PoliciesData>(ep.policies(org.id));
  const save = useAction({ quiet: true, done: "Rules saved" });
  return (
    <div className="grid max-w-3xl gap-4">
      <Panel title="Rules for everyone"><Load q={q}>{(p) => (
        <form className="grid gap-4" onSubmit={(e) => {
          const f = read(e);
          save.mutate({ method: "PATCH", path: ep.policies(org.id), body: { mfa_required: f.has("mfa"), sso_required: f.has("sso"), ip_allowlist: lines(text(f, "ips")), max_autonomy: f.get("autonomy"), session_hours: f.get("hours") ? Number(f.get("hours")) : null, retention_min_days: Number(f.get("min")), retention_max_days: Number(f.get("max")) } });
        }}><fieldset disabled={!can} className="grid gap-4">
          <div><Check name="mfa" defaultChecked={p.mfa_required} label="Everyone needs a second step after the password" hint="Your company sign-in takes care of this itself." />
            <Check name="sso" defaultChecked={p.sso_required} label="Members have to use the company sign-in" hint="Owners with a second step can still use a password, in case the company sign-in fails." /></div>
          <TextArea label="Networks that may connect" name="ips" mono defaultValue={p.ip_allowlist.join("\n")} error={save.error?.fields.ip_allowlist} hint={`One address or range per line. Empty means anywhere. You are connecting from ${p.your_ip}.`} />
          <TextField label="Sign in again after (hours)" name="hours" type="number" min={1} max={2160} defaultValue={p.session_hours ?? ""} placeholder="No limit" />
          <SelectField label="The most OmniQA may do in any project" name="autonomy" defaultValue={p.max_autonomy} hint="Projects that allow more are lowered right away."><option value="observe">Observe: look only, never change data</option><option value="test">Test: fill in forms and change test data</option><option value="repair">Repair: also propose fixes on a separate branch</option></SelectField>
          <div className="grid gap-4 sm:grid-cols-2"><TextField label="Keep evidence at least (days)" name="min" type="number" required min={1} max={3650} defaultValue={p.retention_min_days} /><TextField label="Keep evidence at most (days)" name="max" type="number" required min={1} max={3650} defaultValue={p.retention_max_days} /></div>
          <FormError error={save.error} />{can && <div><Button type="submit" look="primary" busy={save.isPending}>Save rules</Button></div>}
        </fieldset></form>)}</Load></Panel>
      {can && <Key />}
    </div>
  );
}

function Key() {
  const { org } = useSession();
  const owner = useCanEverything();
  const path = ep.encryptionKey(org.id);
  const [busy, setBusy] = useState(false);
  const q = useGet<EncryptionKey>(path, undefined, { every: busy && 5_000 });
  const working = !!q.data?.reencrypting;
  if (working !== busy) setBusy(working);
  const set = useAction({ quiet: true, done: "Key saved" });
  const act = useAction();
  return (
    <Panel title="Your own encryption key"><Load q={q}>{(k) => !k.available ? <p className="text-muted">This OmniQA server does not offer this.</p> : (
      <div className="grid gap-4">
        <p className="max-w-prose">Passwords and tokens that you store here are always encrypted. With your own AWS KMS key you can also take the access away: turn the key off in AWS, and OmniQA cannot read them after five minutes at most.</p>
        <Facts items={[["Now", k.active ? <Code>{k.key_arn}</Code> : "OmniQA’s own key"], ...(k.since ? [["Since", dateTime(k.since)] as [string, string]] : [])]} />
        {k.reencrypting > 0 && <Note><p>{plural(k.reencrypting, "stored secret")} still use another key. Keep both keys working until this is done.</p>{owner && <Button look="quiet" busy={act.isPending} onClick={() => act.mutate({ path: ep.reencrypt(org.id) })}>Continue now</Button>}</Note>}
        {owner ? <>
          <form className="grid gap-4" onSubmit={(e) => set.mutate({ method: "PUT", path, body: { key_arn: text(read(e), "key_arn") } })}>
            <details><summary className="cursor-pointer font-medium">First add this to the key policy in AWS</summary><div className="mt-2"><Pre label="Key policy">{k.required_policy}</Pre></div></details>
            <TextField label="ARN of the key" name="key_arn" required maxLength={300} placeholder="arn:aws:kms:ap-south-1:111122223333:key/…" autoComplete="off" spellCheck={false} /><FormError error={set.error} /><div><Button type="submit" busy={set.isPending}>{k.active ? "Change key" : "Use this key"}</Button></div>
          </form>
          {k.active && <div><Confirm label="Go back to OmniQA’s key" title="Stop using your own key?" text="Everything is encrypted again with OmniQA’s key. Keep your key working until that is done." confirm="Stop using it" busy={act.isPending} onConfirm={() => act.mutate({ method: "DELETE", path })} /></div>}
        </> : <OwnersOnly />}
      </div>)}</Load></Panel>
  );
}
