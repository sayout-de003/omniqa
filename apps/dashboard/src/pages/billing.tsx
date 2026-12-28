import { useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useEffect, useRef, useState } from "react";
import { useSearchParams } from "react-router";
import { ep } from "../api/endpoints";
import { refresh, useAction, useCan, useGet, useList } from "../api/hooks";
import type { Checkout, Invoice, Page, Payment, Plan, Subscription, Usage, UsageMeter } from "../api/types";
import { Button, Confirm, Empty, Failed, FormError, ListTable, Load, Note, Panel, Status, Table, Tag, TextField, TextLink } from "../components/ui";
import { amount, dateTime, inr, meterName, num, words } from "../lib/format";
import { leave } from "../lib/leave";

const values = (e: FormEvent<HTMLFormElement>) => { e.preventDefault(); return new FormData(e.currentTarget); };
const GRACE_DAYS = 14;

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
export function UsagePage() {
  const manage = useCan()("billing:manage");
  const usage = useGet<Usage>(ep.usage);
  const sub = useGet<Subscription>(ep.subscription);
  const plans = useGet<Page<Plan>>(ep.plans);
  const invoices = useList<Invoice>(ep.invoices);
  const [params, setParams] = useSearchParams();
  const change = useAction<Subscription>({ done: "Saved" });
  const checkout = useAction<Checkout>({ onSuccess: (r) => leave(r.checkout_url) });
  const cancel = useAction({ done: "Saved" });
  const planName = (key: string | null | undefined) => plans.data?.items.find((p) => p.key === key)?.name ?? words(key);
  const now = plans.data?.items.find((p) => p.key === sub.data?.plan);
  const dearer = (p: Plan) => !!now && now.price_inr !== null && p.price_inr !== null && p.price_inr > now.price_inr;
  const online = !!sub.data?.payment_provider;
  const cap = useAction({ quiet: true, done: "Spending limit saved" });
  const limit = (v: number | null | undefined) => (v == null ? "No limit" : num(v));
  return (
    <div className="grid gap-4 xl:grid-cols-2">
      {params.get("payment") && <PaymentReturn id={params.get("payment")!} manage={manage} close={() => setParams({}, { replace: true })} />}
      {sub.data && <Overdue sub={sub.data} className="xl:col-span-2" />}
      <Panel title="Usage this period"><Load q={usage}>{(u) => <div className="grid gap-4"><UsageMeters usage={u} /><p>From {dateTime(u.period_start)} to {dateTime(u.period_end)}. Extra usage so far: {inr(u.overage_inr * 100)}, before tax.</p><p className="text-muted">{Object.entries(u.counts).map(([k, n]) => `${words(k)}: ${num(n)} of ${limit(u.count_limits[k])}`).join(" · ")}</p></div>}</Load></Panel>
      <Panel title="Spending limit"><Load q={sub}>{(s) => (
        <form className="grid gap-4" onSubmit={(e) => { const f = values(e); cap.mutate({ method: "PUT", path: ep.spendingCap, body: { spending_cap_inr: f.get("cap") ? Number(f.get("cap")) : null } }); }}>
          <TextField label="Most to spend on extra usage each month (₹)" name="cap" type="number" min={0} step={1} defaultValue={s.spending_cap_inr ?? ""} disabled={!manage} hint="Leave empty to stop when the plan’s allowance is used up." /><FormError error={cap.error} />{manage && <div><Button type="submit" busy={cap.isPending}>Save limit</Button></div>}
        </form>)}</Load></Panel>
      <Panel title="Plan" flush className="xl:col-span-2">{plans.data && sub.data ? <Table label="Plans" rows={plans.data.items.map((p) => ({ ...p, id: p.key }))} columns={[
        { head: "Plan", cell: (p) => <>{p.name} {p.key === sub.data?.plan && <Tag>Your plan</Tag>}</> }, { head: "Per month, before tax", right: true, cell: (p) => (p.price_inr === null ? "By contract" : inr(p.price_inr * 100)) }, { head: "Projects", right: true, cell: (p) => limit(p.limits.projects) }, { head: "Members", right: true, cell: (p) => limit(p.limits.members) }, { head: "Local agents", right: true, cell: (p) => limit(p.limits.local_agents) }, { head: "Runs at once", right: true, cell: (p) => limit(p.limits.concurrent_runs) },
        { head: "Actions", cell: (p) => manage && p.key !== sub.data?.plan && p.key !== sub.data?.next_plan && p.price_inr !== null && now?.price_inr !== null && (p.key === "free" && online ? null : online && dearer(p)
          ? <Confirm look="quiet" label="Choose" busy={checkout.isPending} title={`Change to ${p.name}?`} text={`You pay the first month, ${inr(p.price_inr * 100)} before tax, on the page of ${words(sub.data?.payment_provider)}. The plan starts when the payment is confirmed.`} confirm="Continue to payment" onConfirm={() => checkout.mutate({ path: ep.checkout, body: { plan: p.key } })} />
          : <Confirm look="quiet" label="Choose" title={`Change to ${p.name}?`} text={online ? "The new plan starts at the end of this month. Until then nothing changes." : "The new limits apply right away."} confirm="Change plan" onConfirm={() => change.mutate({ path: ep.plan, body: { plan: p.key } })} />) },
      ]} /> : plans.error || sub.error ? <Failed error={(plans.error ?? sub.error)!} /> : <p className="p-4">Loading…</p>}
        {sub.data && (sub.data.next_plan || (manage && online && now?.price_inr != null && now.key !== "free")) && <div className="flex flex-wrap items-center justify-between gap-3 border-t border-line p-4">
          {sub.data.next_plan ? <><p>{sub.data.next_plan === "free" ? `Your ${planName(sub.data.plan)} plan is cancelled. It ends on` : `You change to the ${planName(sub.data.next_plan)} plan on`} {dateTime(sub.data.change_at)}.</p>{manage && <Button busy={cancel.isPending} onClick={() => cancel.mutate({ method: "DELETE", path: ep.cancelPlan })}>Keep {planName(sub.data.plan)}</Button>}</>
            : <><p className="text-muted">You can cancel at any time.</p><Confirm label="Cancel plan" busy={cancel.isPending} title="Cancel your plan?" text="You keep it until the end of this month, and then move to the Free plan. Nothing is deleted. Open invoices still have to be paid." confirm="Cancel plan" onConfirm={() => cancel.mutate({ path: ep.cancelPlan })} /></>}</div>}</Panel>
      <Panel title="Invoices" flush className="xl:col-span-2"><ListTable q={invoices} label="Invoices" empty={<Empty title="No invoices yet" />} columns={[{ head: "Period", cell: (i) => `${dateTime(i.period_start)} to ${dateTime(i.period_end)}` }, { head: "Amount", right: true, cell: (i) => inr(i.amount_paise) }, { head: "For", cell: (i) => (i.kind === "upgrade" ? "Start of a plan" : "Month") }, { head: "Status", cell: (i) => <><Status value={i.status === "open" ? "pending" : i.status} label={i.status === "open" ? "Not paid" : undefined} />{i.status === "open" && i.due_at && <p className="text-muted">Due {dateTime(i.due_at)}</p>}{i.paid_at && <p className="text-muted">{dateTime(i.paid_at)}</p>}</> },
        { head: "Actions", cell: (i) => manage && online && i.status === "open" && <Button look="quiet" busy={checkout.isPending} onClick={() => checkout.mutate({ path: ep.payInvoice(i.id) })}>Pay</Button> }]} /></Panel>
    </div>
  );
}

/** Shown while an invoice is overdue. Runs stop 14 days after that began. */
export function Overdue({ sub, className, link }: { sub: Subscription; className?: string; link?: boolean }) {
  if (!sub.past_due_since) return null;
  const until = new Date(sub.past_due_since);
  until.setUTCDate(until.getUTCDate() + GRACE_DAYS);
  return <div className={className}><Note tone="bad"><strong>An invoice is overdue.</strong> {sub.status === "suspended" ? "New runs are stopped until it is paid. Your data is kept." : `Pay it before ${dateTime(until.toISOString())}. After that, new runs stop.`}{link && <> <TextLink to="/settings/usage">Open billing</TextLink></>}</Note></div>;
}

/** After the provider's payment page. Only the provider's confirmation counts, not that the browser came back. */
function PaymentReturn({ id, manage, close }: { id: string; manage: boolean; close: () => void }) {
  const waiting = (s?: string) => s === undefined || s === "open" || s === "creating";
  const client = useQueryClient();
  const [settled, setSettled] = useState(false);
  const q = useGet<Payment>(ep.payment(id), undefined, { every: settled ? false : 5_000 });
  const status = q.data?.status;
  useEffect(() => {
    if (settled || waiting(status)) return;
    setSettled(true);
    void refresh(client); // the plan and the invoice have changed too
  }, [settled, status, client]);
  const ask = useAction<Payment>({ quiet: true });
  const asked = useRef(false);
  const { mutate } = ask;
  useEffect(() => {
    if (!manage || asked.current) return;
    asked.current = true;
    mutate({ path: ep.paymentRefresh(id) });
  }, [manage, id, mutate]);
  return (
    <Panel title="Your payment" className="xl:col-span-2" actions={<Button look="quiet" onClick={close}>Hide</Button>}>
      <Load q={q} rows={2}>{(p) => <div role="status" className="grid justify-items-start gap-2">
        <p>{inr(p.amount_paise)} through {words(p.provider)}</p>
        {p.status === "paid" ? <><Status value="paid" label="Paid" /><p>{p.paid_at && `Confirmed ${dateTime(p.paid_at)}. `}Thank you.</p></>
          : p.status === "failed" ? <><Status value="failed" label="Failed" /><p>The payment did not go through. You can try again under Invoices.</p></>
            : p.status === "expired" ? <><Status value="failed" label="Expired" /><p>The payment page has expired. Nothing was paid. You can try again under Invoices.</p></>
              : <><Status value="pending" label="Not confirmed yet" /><p>{words(p.provider)} has not confirmed the payment. This can take a few minutes.</p>{manage && <Button busy={ask.isPending} onClick={() => ask.mutate({ path: ep.paymentRefresh(id) })}>Check again</Button>}</>}
        {p.detail && <p className="text-bad">{p.detail}</p>}
        <FormError error={ask.error} /></div>}</Load>
    </Panel>
  );
}
