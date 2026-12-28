import { type FormEvent, useState } from "react";
import { ep } from "../api/endpoints";
import { useAction, useGet, useList } from "../api/hooks";
import type { Delivery, NotificationTarget } from "../api/types";
import { Button, Check, Confirm, Dialog, Empty, FormError, ListTable, Load, Panel, SecretOnce, SelectField, Status, TextArea, TextField, Time } from "../components/ui";
import { lines, num, words } from "../lib/format";

const values = (e: FormEvent<HTMLFormElement>) => { e.preventDefault(); return new FormData(e.currentTarget); };
const addresses: Record<string, { label: string; example: string; hint?: string }> = {
  slack: { label: "Slack incoming webhook URL", example: "https://hooks.slack.com/…" },
  teams: { label: "Teams webhook URL", example: "https://", hint: "In Teams, open Workflows for the channel and choose “Post to a channel when a webhook request is received”." },
  webhook: { label: "Webhook URL", example: "https://" },
};
const names: Record<string, string> = { "quality.weekly": "Weekly summary", "billing.payment_due": "Payment due", "usage.threshold": "Usage close to its limit", "finding.reminder": "Reminder of open findings" };
const eventName = (e: string) => names[e] ?? words(e);

export function Notifications() {
  const q = useList<NotificationTarget>(ep.targets);
  const events = useGet<string[]>(ep.targetEvents);
  const [open, setOpen] = useState(false);
  const [kind, setKind] = useState("slack");
  const add = useAction<{ signing_secret: string | null }>({ quiet: true, onSuccess: (r) => { if (!r.signing_secret) setOpen(false); } });
  const act = useAction();
  const test = useAction({ done: "Test notification queued. See its result under History." });
  const [history, setHistory] = useState<NotificationTarget | null>(null);
  return (
    <>
      <Panel title="Notifications" flush actions={<Button onClick={() => { add.reset(); setOpen(true); }}>Add target</Button>}><ListTable q={q} label="Notification targets" empty={<Empty title="No notifications">Send results to Slack, Microsoft Teams, email or your own webhook.</Empty>} columns={[
        { head: "Name", cell: (t) => t.name }, { head: "Sends to", cell: (t) => <>{words(t.kind)}<p className="text-muted">{t.host ?? t.recipients.join(", ")}</p></> }, { head: "Events", wide: true, cell: (t) => t.events.map((e) => (e === "*" ? "All" : eventName(e))).join(", ") }, { head: "State", cell: (t) => <Status value={t.state === "connected" ? "active" : "off"} /> },
        { head: "Actions", cell: (t) => <div className="flex gap-1"><Button look="quiet" disabled={t.state !== "connected"} onClick={() => test.mutate({ path: ep.targetTest(t.id) })}>Send test</Button><Button look="quiet" onClick={() => setHistory(t)}>History</Button><Button look="quiet" onClick={() => act.mutate({ method: "PATCH", path: ep.target(t.id), body: { enabled: t.state !== "connected" } })}>{t.state === "connected" ? "Turn off" : "Turn on"}</Button><Confirm look="quiet" label="Delete" title={`Delete ${t.name}?`} text="Nothing more is sent to it." confirm="Delete target" onConfirm={() => act.mutate({ method: "DELETE", path: ep.target(t.id) })} /></div> },
      ]} /></Panel>
      <Dialog title="Add notification target" open={open} onClose={() => { setOpen(false); add.reset(); }}>{add.data?.signing_secret ? <SecretOnce value={add.data.signing_secret} note="Use this secret to check the signature of each webhook. It is shown only now." /> : (
        <form className="grid gap-4" onSubmit={(e) => { const f = values(e); add.mutate({ path: ep.targets, body: { kind, name: f.get("name"), events: f.getAll("event"), ...(kind === "email" ? { recipients: lines(String(f.get("recipients"))) } : { url: f.get("url") }) } }); }}>
          <SelectField label="Type" value={kind} onChange={(e) => setKind(e.target.value)}><option value="slack">Slack</option><option value="teams">Microsoft Teams</option><option value="email">Email</option><option value="webhook">Webhook</option></SelectField><TextField label="Name" name="name" required maxLength={120} />
          {kind === "email" ? <TextArea label="Recipients" name="recipients" required hint="One per line. Members of this organization only." /> : <TextField key={kind} label={addresses[kind].label} name="url" type="url" required autoComplete="off" placeholder={addresses[kind].example} hint={addresses[kind].hint} />}
          <Load q={events}>{(all) => <fieldset><legend className="font-medium">Send when</legend>{all.map((e) => <Check key={e} name="event" value={e} label={eventName(e)} defaultChecked={["run.failed", "gate.failed", "finding.critical"].includes(e)} />)}</fieldset>}</Load>
          <FormError error={add.error} /><Button type="submit" look="primary" busy={add.isPending}>Add target</Button>
        </form>)}</Dialog>
      <Dialog title={`Messages to ${history?.name ?? ""}`} open={history !== null} onClose={() => setHistory(null)}>{history && <History target={history} />}</Dialog>
    </>
  );
}

function History({ target }: { target: NotificationTarget }) {
  const q = useList<Delivery>(ep.targetDeliveries(target.id), undefined, { every: 5_000 });
  return <ListTable q={q} label="Messages" empty={<Empty title="Nothing sent yet" />} columns={[
    { head: "Message", wide: true, cell: (d) => <>{d.event === "test" ? "Test" : eventName(d.event)}{d.last_error && <p className="text-bad">{d.last_error}</p>}</> },
    { head: "State", cell: (d) => <Status value={d.status} /> }, { head: "Tries", right: true, cell: (d) => num(d.attempts) }, { head: "When", cell: (d) => <Time value={d.created_at} /> },
  ]} />;
}
