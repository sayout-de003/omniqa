import { dateTime, num, words } from "./format";

const CODES = ["severity", "status", "confidence", "result", "kind", "gate", "finding_status", "category", "part"];
const MOMENT = /^\d{4}-\d\d-\d\dT\d\d:\d\d/;

/** One value of a report as text. An unknown value is a dash, never a zero. */
export function reportValue(v: unknown, unit = "", key = ""): string {
  if (v === null || v === undefined || v === "") return "–";
  if (typeof v === "boolean") return v ? "Yes" : "No";
  if (typeof v === "number") return `${num(v)}${unit === "%" ? "%" : unit ? ` ${unit}` : ""}`;
  if (Array.isArray(v)) return v.length ? v.map((x) => reportValue(x)).join(", ") : "–";
  if (typeof v === "object") return Object.entries(v).map(([k, x]) => `${words(k)}: ${reportValue(x)}`).join(", ") || "–";
  const s = String(v);
  if (MOMENT.test(s)) return dateTime(s);
  return CODES.includes(key) ? words(s) : unit ? `${s} ${unit}` : s;
}

/** Dates of a form as moments: from the start of the first day to the end of the last one, in UTC. */
export function period(from: string, to: string) {
  const end = to ? new Date(`${to}T00:00:00Z`) : null;
  end?.setUTCDate(end.getUTCDate() + 1);
  return { from: from ? `${from}T00:00:00Z` : undefined, to: end && !Number.isNaN(end.getTime()) ? end.toISOString() : undefined };
}
