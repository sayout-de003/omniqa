const n = new Intl.NumberFormat();
export const num = (v: number | null | undefined) => (v == null ? "–" : n.format(v));

export function plural(count: number, one: string, many = `${one}s`) {
  return `${num(count)} ${count === 1 ? one : many}`;
}

export function dateTime(v: string | null | undefined) {
  return v ? new Date(v).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }) : "–";
}

export function ago(v: string | null | undefined, now = Date.now()) {
  if (!v) return "never";
  const s = Math.round((new Date(v).getTime() - now) / 1000);
  const f = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" });
  const a = Math.abs(s);
  if (a < 60) return f.format(s, "second");
  if (a < 3600) return f.format(Math.round(s / 60), "minute");
  if (a < 86400) return f.format(Math.round(s / 3600), "hour");
  return f.format(Math.round(s / 86400), "day");
}

export function duration(from: string | null | undefined, to: string | null | undefined, now = Date.now()) {
  if (!from) return "–";
  const s = Math.max(0, Math.round(((to ? new Date(to).getTime() : now) - new Date(from).getTime()) / 1000));
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`;
  return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
}

export function bytes(v: number) {
  if (v < 1024) return `${v} B`;
  if (v < 1024 ** 2) return `${(v / 1024).toFixed(1)} KB`;
  return `${(v / 1024 ** 2).toFixed(1)} MB`;
}

/** confirmed_bug -> Confirmed bug */
export function words(v: string | null | undefined) {
  if (!v) return "–";
  const s = v.replace(/[_.]/g, " ");
  return s[0].toUpperCase() + s.slice(1);
}

export const inr = (paise: number) => new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR" }).format(paise / 100);
export const lines = (v: string) => v.split("\n").map((x) => x.trim()).filter(Boolean);

/** Usage meters: browser_seconds -> "Browser", in minutes. */
export const amount = (meter: string, v: number) => (meter.endsWith("bytes") ? bytes(v) : meter.endsWith("seconds") ? `${num(Math.round(v / 6) / 10)} min` : num(Math.round(v)));
export const meterName = (meter: string) => words(meter.replace(/_(seconds|bytes)$/, "")).replace("Llm", "AI").replace("Api", "API");
