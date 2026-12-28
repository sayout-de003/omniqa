import { type ComponentProps, type ReactNode, useEffect, useId, useRef, useState } from "react";
import { Link, NavLink, type LinkProps } from "react-router";
import type { ApiError } from "../api/client";
import type { Confidence, EvidenceLevel, Severity } from "../api/types";
import { ago, dateTime, words } from "../lib/format";

const cx = (...c: (string | false | null | undefined)[]) => c.filter(Boolean).join(" ");

// ------------------------------------------------------------------ buttons
const button = "inline-flex min-h-8 items-center justify-center gap-1.5 rounded-md px-3 py-1 font-medium whitespace-nowrap no-underline disabled:opacity-55 pointer-coarse:min-h-10";
const looks = {
  primary: "bg-accent text-on-accent hover:opacity-90",
  plain: "border border-control bg-panel text-ink hover:bg-raised",
  quiet: "text-accent hover:bg-raised",
  danger: "border border-bad bg-panel text-bad hover:bg-raised",
};
type Look = keyof typeof looks;

export function Button({ look = "plain", busy, className, children, disabled, ...p }: ComponentProps<"button"> & { look?: Look; busy?: boolean }) {
  return (
    <button type="button" {...p} disabled={disabled || busy} aria-busy={busy || undefined} className={cx(button, looks[look], className)}>
      {busy && <span aria-hidden="true" className="size-3 animate-spin rounded-full border-2 border-current border-t-transparent" />}
      {children}
    </button>
  );
}
export const ButtonLink = ({ look = "plain", className, ...p }: LinkProps & { look?: Look }) => (
  <Link {...p} className={cx(button, looks[look], className)} />
);
export const TextLink = ({ className, ...p }: LinkProps) => (
  <Link {...p} className={cx("text-accent underline decoration-1 underline-offset-2", className)} />
);

// ------------------------------------------------------------------ fields
export const control = "w-full min-h-8 rounded-md border border-control bg-panel px-2.5 py-1 text-ink placeholder:text-muted disabled:opacity-60 aria-invalid:border-bad pointer-coarse:min-h-10";

export function Field({ label, hint, error, children, className }: {
  label: string; hint?: ReactNode; error?: string | null; className?: string;
  children: (p: { id: string; "aria-describedby"?: string; "aria-invalid"?: true }) => ReactNode;
}) {
  const id = useId();
  const described = [hint && `${id}-h`, error && `${id}-e`].filter(Boolean).join(" ") || undefined;
  return (
    <div className={cx("grid content-start gap-1", className)}>
      <label htmlFor={id} className="font-medium">{label}</label>
      {children({ id, "aria-describedby": described, "aria-invalid": error ? true : undefined })}
      {hint && <p id={`${id}-h`} className="text-xs text-muted">{hint}</p>}
      {error && <p id={`${id}-e`} className="text-xs text-bad">{error}</p>}
    </div>
  );
}
type FieldProps = { label: string; hint?: ReactNode; error?: string | null; className?: string };
export const TextField = ({ label, hint, error, className, ...p }: FieldProps & Omit<ComponentProps<"input">, "className">) => (
  <Field {...{ label, hint, error, className }}>{(a) => <input {...a} {...p} className={control} />}</Field>
);
export const TextArea = ({ label, hint, error, className, mono, ...p }: FieldProps & { mono?: boolean } & Omit<ComponentProps<"textarea">, "className">) => (
  <Field {...{ label, hint, error, className }}>{(a) => <textarea rows={3} {...a} {...p} className={cx(control, mono && "font-mono text-xs")} />}</Field>
);
export const SelectField = ({ label, hint, error, className, children, ...p }: FieldProps & Omit<ComponentProps<"select">, "className">) => (
  <Field {...{ label, hint, error, className }}>{(a) => <select {...a} {...p} className={control}>{children}</select>}</Field>
);
export const Check = ({ label, hint, ...p }: { label: ReactNode; hint?: string } & ComponentProps<"input">) => (
  <label className="flex items-start gap-2 py-1">
    <input type="checkbox" {...p} className="mt-0.5 size-4 shrink-0 accent-accent" />
    <span>{label}{hint && <span className="block text-xs text-muted">{hint}</span>}</span>
  </label>
);
export const FormError = ({ error }: { error: ApiError | null | undefined }) =>
  error ? <p role="alert" className="rounded-md border border-bad px-3 py-2 text-bad">{error.message}</p> : null;

// ------------------------------------------------------------------ status
type Tone = "good" | "bad" | "warn" | "info" | "none";
const toneText: Record<Tone, string> = { good: "text-good", bad: "text-bad", warn: "text-warn", info: "text-info", none: "text-muted" };
const toneIcon: Record<Tone, string> = { good: "✓", bad: "✕", warn: "!", info: "◔", none: "○" };
const tones: Record<string, Tone> = {
  passed: "good", completed: "good", ready: "good", connected: "good", verified: "good", verified_fixed: "good", approved: "good", merged: "good", active: "good", delivered: "good", sent: "good", paid: "good",
  failed: "bad", verification_failed: "bad", confirmed_bug: "bad", dead: "bad", rejected: "bad", unreachable: "bad", expired_credentials: "bad", insufficient_permissions: "bad", revoked_access: "bad",
  partial: "warn", blocked: "warn", paused: "warn", flaky_test: "warn", needs_validation: "warn", potential_bug: "warn", regression: "bad", security_vulnerability: "bad",
  queued: "info", running: "info", analyzing: "info", discovering: "info", planning: "info", investigating: "info", validating: "info", verifying: "info", drafting: "info", observed: "info", pr_open: "info", proposed: "info", leased: "info", pending: "info",
};
/** Icon and word together, so state never depends on color. */
export function Status({ value, label }: { value: string; label?: string }) {
  const t = tones[value] ?? "none";
  return <span className="inline-flex items-center gap-1.5 whitespace-nowrap"><span aria-hidden="true" className={cx("w-3 text-center font-bold", toneText[t])}>{toneIcon[t]}</span>{label ?? words(value)}</span>;
}
export function SeverityTag({ value }: { value: Severity }) {
  const look = { critical: "bg-bad text-panel", high: "border border-bad text-bad", medium: "border border-warn text-warn", low: "border border-control text-muted", info: "border border-control text-muted" }[value];
  return <span className={cx("inline-block rounded-sm px-1.5 text-xs font-medium leading-5", look)}><span className="sr-only">Severity: </span>{words(value)}</span>;
}
/** Confidence uses filled bars and words, never the severity colors, so the two cannot be confused. */
export function ConfidenceTag({ value }: { value: Confidence }) {
  const n = { high: 3, medium: 2, low: 1 }[value];
  return (
    <span className="inline-flex items-center gap-1.5 whitespace-nowrap">
      <span aria-hidden="true" className="inline-flex items-end gap-0.5">{[1, 2, 3].map((i) => <i key={i} className={cx("w-1 rounded-[1px]", i <= n ? "bg-ink" : "bg-line")} style={{ height: 3 + i * 3 }} />)}</span>
      <span className="sr-only">Confidence: </span>{words(value)}
    </span>
  );
}
const levels: Record<EvidenceLevel, string> = {
  deterministic: "Failed check", runtime: "Seen at runtime", correlated: "Several signals agree", ai_interpretation: "AI interpretation",
};
export const EvidenceLevelTag = ({ value }: { value: EvidenceLevel }) =>
  value === "ai_interpretation" ? <AiTag /> : <span>{levels[value]}</span>;
export const AiTag = () => (
  <span title="Written by a language model. It does not confirm a defect." className="inline-block rounded-sm border border-dashed border-info px-1.5 text-xs leading-5 text-info">AI interpretation, not verified</span>
);
export const Tag = ({ children }: { children: ReactNode }) => <span className="inline-block rounded-sm bg-raised px-1.5 text-xs leading-5 text-muted">{children}</span>;

// ------------------------------------------------------------------ layout
export function PageHeader({ title, back, meta, actions }: { title: string; back?: { to: string; label: string }; meta?: ReactNode; actions?: ReactNode }) {
  useEffect(() => { document.title = `${title} · OmniQA`; }, [title]);
  return (
    <header className="mb-4 flex flex-wrap items-start justify-between gap-x-6 gap-y-3">
      <div className="min-w-0">
        {back && <TextLink to={back.to} className="text-xs">{back.label}</TextLink>}
        <h1 className="text-xl font-semibold wrap-anywhere">{title}</h1>
        {meta && <div className="mt-1 flex flex-wrap items-center gap-x-4 gap-y-1 text-muted">{meta}</div>}
      </div>
      {actions && <div className="flex flex-wrap gap-2">{actions}</div>}
    </header>
  );
}
export function Panel({ title, actions, children, flush, className }: { title?: string; actions?: ReactNode; children: ReactNode; flush?: boolean; className?: string }) {
  const id = useId();
  return (
    <section aria-labelledby={title ? id : undefined} className={cx("min-w-0 rounded-lg border border-line bg-panel", className)}>
      {title && <div className="flex min-h-11 flex-wrap items-center justify-between gap-2 border-b border-line px-4 py-1.5"><h2 id={id} className="font-semibold">{title}</h2>{actions}</div>}
      <div className={flush ? "" : "p-4"}>{children}</div>
    </section>
  );
}
export function Tabs({ items, label }: { items: { to: string; label: string; end?: boolean }[]; label: string }) {
  return (
    <nav aria-label={label} className="mb-4 flex gap-1 overflow-x-auto border-b border-line">
      {items.map((t) => (
        <NavLink key={t.to} to={t.to} end={t.end} className={({ isActive }) => cx("-mb-px border-b-2 px-3 py-2 whitespace-nowrap -outline-offset-2", isActive ? "border-accent font-medium" : "border-transparent text-muted hover:text-ink")}>{t.label}</NavLink>
      ))}
    </nav>
  );
}
export const Facts = ({ items }: { items: [string, ReactNode][] }) => (
  <dl className="grid grid-cols-[minmax(6rem,max-content)_minmax(0,1fr)] gap-x-4 gap-y-1.5">
    {items.map(([k, v]) => <div key={k} className="contents"><dt className="text-muted">{k}</dt><dd className="min-w-0 wrap-anywhere">{v}</dd></div>)}
  </dl>
);
export const Stat = ({ label, value, to, note }: { label: string; value: ReactNode; to?: string; note?: string }) => (
  <div className="min-w-0 px-4 py-3">
    <dt className="text-muted">{to ? <TextLink to={to}>{label}</TextLink> : label}</dt>
    <dd className="text-2xl font-semibold tabular-nums">{value}</dd>
    {note && <dd className="text-xs text-muted">{note}</dd>}
  </div>
);
export const Stats = ({ children }: { children: ReactNode }) => (
  <dl className="mb-4 grid grid-cols-2 rounded-lg border border-line bg-panel md:grid-cols-4">{children}</dl>
);
export const Time = ({ value }: { value: string | null | undefined }) =>
  value ? <time dateTime={value} title={dateTime(value)} className="whitespace-nowrap">{ago(value)}</time> : <>–</>;
export const Code = ({ children }: { children: ReactNode }) => <code className="font-mono text-xs wrap-anywhere">{children}</code>;
export const Pre = ({ children, label }: { children: ReactNode; label: string }) => (
  <pre tabIndex={0} aria-label={label} className="max-h-96 overflow-auto rounded-md bg-raised p-3 font-mono text-xs">{children}</pre>
);

// ------------------------------------------------------------------ loading, empty, error
export function Loading({ rows = 4 }: { rows?: number }) {
  return (
    <div role="status" className="grid gap-3 p-4">
      <span className="sr-only">Loading</span>
      {Array.from({ length: rows }, (_, i) => <span key={i} aria-hidden="true" className="h-4 animate-pulse rounded-sm bg-raised" style={{ width: `${88 - (i % 3) * 17}%` }} />)}
    </div>
  );
}
export const Empty = ({ title, children, action }: { title: string; children?: ReactNode; action?: ReactNode }) => (
  <div className="grid justify-items-start gap-2 p-4 py-8 sm:justify-items-center sm:text-center">
    <p className="font-medium">{title}</p>
    {children && <p className="max-w-prose text-muted">{children}</p>}
    {action}
  </div>
);
export const Failed = ({ error, retry }: { error: ApiError; retry?: () => void }) => (
  <div role="alert" className="grid justify-items-start gap-2 p-4">
    <p className="font-medium text-bad">{error.status === 404 ? "Not found" : error.status === 403 ? "You don’t have access to this" : "This could not be loaded"}</p>
    <p>{error.message}</p>
    {error.requestId && <p className="text-xs text-muted">Request <Code>{error.requestId}</Code></p>}
    {retry && error.status !== 403 && error.status !== 404 && <Button onClick={retry}>Try again</Button>}
  </div>
);
type Query<T> = { data: T | undefined; error: ApiError | null; isPending: boolean; refetch: () => unknown };
/** Keeps showing the last good data when a background refresh fails. */
export function Load<T>({ q, children, rows }: { q: Query<T>; children: (v: T) => ReactNode; rows?: number }) {
  if (q.data !== undefined) return <>{children(q.data)}</>;
  if (q.error) return <Failed error={q.error} retry={() => void q.refetch()} />;
  return <Loading rows={rows} />;
}

// ------------------------------------------------------------------ tables
export type Column<T> = { head: string; cell: (row: T) => ReactNode; right?: boolean; wide?: boolean };
type ListQuery<T> = { items: T[]; error: ApiError | null; isPending: boolean; refetch: () => unknown; hasNextPage: boolean; isFetchingNextPage: boolean; fetchNextPage: () => unknown };
export function Table<T extends { id: string }>({ label, columns, rows }: { label: string; columns: Column<T>[]; rows: T[] }) {
  return (
    <div className="overflow-x-auto" tabIndex={0} role="region" aria-label={label}>
      <table className="w-full border-collapse text-left">
        <thead><tr className="border-b border-line text-xs text-muted">{columns.map((c) => <th key={c.head} scope="col" className={cx("px-4 py-2 font-medium whitespace-nowrap", c.right && "text-right")}>{c.head}</th>)}</tr></thead>
        <tbody>{rows.map((r) => (
          <tr key={r.id} className="border-b border-line last:border-0 hover:bg-raised">
            {columns.map((c) => <td key={c.head} className={cx("px-4 py-2 align-top", c.right && "text-right tabular-nums", c.wide && "min-w-56 wrap-anywhere")}>{c.cell(r)}</td>)}
          </tr>))}</tbody>
      </table>
    </div>
  );
}
export function ListTable<T extends { id: string }>({ q, empty, ...t }: { q: ListQuery<T>; empty: ReactNode; label: string; columns: Column<T>[] }) {
  if (q.isPending) return <Loading />;
  if (q.error && !q.items.length) return <Failed error={q.error} retry={() => void q.refetch()} />;
  if (!q.items.length) return <>{empty}</>;
  return <><Table {...t} rows={q.items} /><More q={q} /></>;
}
export const More = ({ q }: { q: Pick<ListQuery<unknown>, "hasNextPage" | "isFetchingNextPage" | "fetchNextPage"> }) =>
  q.hasNextPage ? <div className="border-t border-line p-2 text-center"><Button look="quiet" busy={q.isFetchingNextPage} onClick={() => void q.fetchNextPage()}>Load more</Button></div> : null;

// ------------------------------------------------------------------ dialog
export function Dialog({ title, open, onClose, children }: { title: string; open: boolean; onClose: () => void; children: ReactNode }) {
  const ref = useRef<HTMLDialogElement>(null);
  const id = useId();
  useEffect(() => {
    const d = ref.current!;
    if (open && !d.open) d.showModal();
    if (!open && d.open) d.close();
  }, [open]);
  return (
    <dialog ref={ref} aria-labelledby={id} onClose={onClose} className="m-auto max-h-[90dvh] w-[min(36rem,calc(100vw-2rem))] overflow-y-auto rounded-lg border border-control bg-panel p-5 text-ink">
      <div className="mb-4 flex items-start justify-between gap-4"><h2 id={id} className="text-lg font-semibold">{title}</h2><Button look="quiet" onClick={onClose}>Close</Button></div>
      {open && children}
    </dialog>
  );
}
/** A button that asks first. `text` says what will happen. */
export function Confirm({ label, title, text, confirm, onConfirm, busy, look = "danger", disabled }: {
  label: string; title: string; text: ReactNode; confirm: string; onConfirm: () => void; busy?: boolean; look?: Look; disabled?: boolean;
}) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <Button look={look} busy={busy} disabled={disabled} onClick={() => setOpen(true)}>{label}</Button>
      <Dialog title={title} open={open} onClose={() => setOpen(false)}>
        <div className="mb-5 max-w-prose">{text}</div>
        <div className="flex justify-end gap-2">
          <Button onClick={() => setOpen(false)}>Cancel</Button>
          <Button look={look === "danger" ? "danger" : "primary"} onClick={() => { setOpen(false); onConfirm(); }}>{confirm}</Button>
        </div>
      </Dialog>
    </>
  );
}
/** A value to enter somewhere else, such as a DNS record. Not for secrets: those use SecretOnce. */
export function CopyValue({ label, value }: { label: string; value: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <div className="flex items-start justify-between gap-3">
      <div className="min-w-0"><p className="text-xs text-muted">{label}</p><Code>{value}</Code></div>
      <Button look="quiet" aria-label={`Copy ${label.toLowerCase()}`} onClick={() => navigator.clipboard.writeText(value).then(() => setCopied(true))}>{copied ? "Copied" : "Copy"}</Button>
    </div>
  );
}
/** A message above a form or a page: what is wrong, or what to know first. */
export const Note = ({ tone = "warn", children }: { tone?: "warn" | "bad" | "good"; children: ReactNode }) => (
  <div role={tone === "bad" ? "alert" : "note"} className={cx("rounded-lg border bg-panel p-3", { warn: "border-warn", bad: "border-bad", good: "border-good" }[tone])}>{children}</div>
);
/** Shows a secret once. */
export function SecretOnce({ value, note }: { value: string; note: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <div className="grid gap-2">
      <p>{note}</p>
      <Pre label="Secret value">{value}</Pre>
      <div><Button onClick={() => navigator.clipboard.writeText(value).then(() => setCopied(true))}>{copied ? "Copied" : "Copy"}</Button></div>
    </div>
  );
}
