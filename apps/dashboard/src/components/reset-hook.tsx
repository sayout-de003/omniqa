import { useState } from "react";
import { ep } from "../api/endpoints";
import { useAction, useCan, useGet, useList } from "../api/hooks";
import type { Environment, ResetHook, TestAccount } from "../api/types";
import { Button, Code, Confirm, Facts, FormError, Load, Note, Pre, SelectField, Status, TextArea, TextField, Time } from "./ui";

/** A call that puts the application's test data back. It changes data, so a person approves it first. */
export function ResetHookView({ env }: { env: Environment }) {
  const can = useCan();
  const q = useGet<ResetHook | null>(ep.resetHook(env.id), undefined, { every: 5_000 });
  const [editing, setEditing] = useState(false);
  const act = useAction({ quiet: true });
  const manage = can("environments:manage");
  if (env.is_production) return <p>This is a production environment. OmniQA never resets its data.</p>;
  return (
    <div className="grid gap-4">
      <p className="text-muted">OmniQA calls this address of your own application to put its test data back. Every change to it needs a new approval.</p>
      <Load q={q}>{(h) => editing || !h ? (manage ? <Form env={env} hook={h} done={() => setEditing(false)} cancel={h ? () => setEditing(false) : undefined} /> : <p>No reset call is set up.</p>) : <>
        <Facts items={[["Call", <Code>{h.method} {h.url}</Code>], ["Signed in as", h.auth_role ?? "Nobody (guest)"], ["Approval", h.approved_at ? <><Status value="approved" /> <Time value={h.approved_at} /></> : <Status value="blocked" label="Waiting for approval" />], ["Last reset", h.last_status ? <><Status value={h.last_status} />{h.last_detail && <p>{h.last_detail}</p>}</> : "Never"]]} />
        {h.body && <Pre label="Body of the call">{JSON.stringify(h.body, null, 2)}</Pre>}
        <FormError error={act.error} />
        <div className="flex flex-wrap gap-2">
          {!h.approved_at && can("runs:approve_sensitive") && <Confirm look="primary" label="Approve" busy={act.isPending} title="Approve this call?" text={<>OmniQA may then send <Code>{h.method} {h.url}</Code> to {env.name}, which changes or deletes its data. Your name is recorded.</>} confirm="Approve call" onConfirm={() => act.mutate({ path: ep.resetHookApprove(env.id) })} />}
          {h.approved_at && can("runs:execute") && <Confirm look="plain" label="Reset now" busy={act.isPending} disabled={h.last_status === "running"} title={`Reset ${env.name} now?`} text="Data that was changed there since the last reset is lost." confirm="Reset now" onConfirm={() => act.mutate({ path: ep.resetEnvironment(env.id) })} />}
          {manage && <><Button onClick={() => setEditing(true)}>Edit</Button><Confirm look="quiet" label="Remove" title="Remove the reset call?" text="OmniQA no longer resets this environment." confirm="Remove" onConfirm={() => act.mutate({ method: "DELETE", path: ep.resetHook(env.id) })} /></>}
        </div></>}</Load>
    </div>
  );
}
function Form({ env, hook, done, cancel }: { env: Environment; hook: ResetHook | null; done: () => void; cancel?: () => void }) {
  const accounts = useList<TestAccount>(ep.accounts(env.id));
  const [bad, setBad] = useState(false);
  const save = useAction({ quiet: true, done: "Saved. A person has to approve it now.", onSuccess: done });
  return (
    <form className="grid gap-4" onSubmit={(e) => {
      e.preventDefault();
      const f = new FormData(e.currentTarget), text = String(f.get("body")).trim();
      let body: unknown = null;
      try { if (text) body = JSON.parse(text); } catch { return setBad(true); }
      if (body !== null && (typeof body !== "object" || Array.isArray(body))) return setBad(true);
      setBad(false);
      save.mutate({ method: "PUT", path: ep.resetHook(env.id), body: { url: f.get("url"), method: f.get("method"), body, auth_role: f.get("auth_role") || null } });
    }}>
      {hook?.approved_at && <Note>The approval ends when you save a change.</Note>}
      <div className="grid gap-4 sm:grid-cols-[8rem_minmax(0,1fr)]"><SelectField label="Method" name="method" defaultValue={hook?.method ?? "POST"}>{["POST", "PUT", "DELETE"].map((m) => <option key={m}>{m}</option>)}</SelectField><TextField label="Path or address" name="url" required maxLength={2000} defaultValue={hook?.url} placeholder="/test/reset" hint="On one of the environment’s allowed hosts." error={save.error?.fields.url} /></div>
      <TextArea label="JSON body (optional)" name="body" mono defaultValue={hook?.body ? JSON.stringify(hook.body, null, 2) : ""} hint="No passwords or keys. To sign in, choose a test account." error={bad ? "Write a JSON object, such as {\"scope\": \"all\"}." : null} />
      <SelectField key={accounts.items.length} label="Sign in as" name="auth_role" defaultValue={hook?.auth_role ?? ""}><option value="">Nobody (guest)</option>{accounts.items.map((a) => <option key={a.id}>{a.role}</option>)}</SelectField>
      <FormError error={save.error} /><div className="flex gap-2"><Button type="submit" look="primary" busy={save.isPending}>Save</Button>{cancel && <Button onClick={cancel}>Cancel</Button>}</div>
    </form>
  );
}
