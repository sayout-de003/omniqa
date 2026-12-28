import { lines } from "./format";

/** Reads "name=value" lines. Throws with the line that is wrong. */
export function keyValues(text: string): Record<string, string> {
  return Object.fromEntries(lines(text).map((l) => {
    const i = l.indexOf("=");
    if (i < 1) throw new Error(`Write name=value: “${l.slice(0, 60)}”`);
    return [l.slice(0, i).trim(), l.slice(i + 1).trim()];
  }));
}
export const showKeyValues = (v: Record<string, string>) => Object.entries(v).map(([k, x]) => `${k}=${x}`).join("\n");

/** Splits a command into its arguments. Quotes keep spaces together. Nothing else is special, as no shell runs it. */
export function argv(line: string): string[] {
  const out: string[] = [];
  let word = "", inWord = false, quote = "";
  for (const c of line) {
    if (quote) { if (c === quote) quote = ""; else word += c; }
    else if (c === '"' || c === "'") { quote = c; inWord = true; }
    else if (/\s/.test(c)) { if (inWord) out.push(word); word = ""; inWord = false; }
    else { word += c; inWord = true; }
  }
  if (quote) throw new Error(`A quote is not closed: ${line.slice(0, 60)}`);
  if (inWord) out.push(word);
  return out;
}
export const showArgv = (args: string[]) => args.map((a) => (a && !/[\s"']/.test(a) ? a : a.includes('"') ? `'${a}'` : `"${a}"`)).join(" ");

/** Puts each item below its parent. An item whose parent is not in the list stays at the top, so nothing is hidden. */
export function asTree<T extends { id: string; parent_id: string | null }>(items: T[]): { item: T; depth: number }[] {
  const ids = new Set(items.map((i) => i.id));
  const below = new Map<string | null, T[]>();
  for (const i of items) {
    const p = i.parent_id && i.parent_id !== i.id && ids.has(i.parent_id) ? i.parent_id : null;
    below.set(p, [...(below.get(p) ?? []), i]);
  }
  const out: { item: T; depth: number }[] = [];
  const seen = new Set<string>();
  const add = (item: T, depth: number) => {
    if (seen.has(item.id)) return;
    seen.add(item.id);
    out.push({ item, depth });
    for (const c of below.get(item.id) ?? []) add(c, depth + 1);
  };
  for (const i of below.get(null) ?? []) add(i, 0);
  for (const i of items) add(i, 0); // items that are each other's parent
  return out;
}

/** The file that was chosen in a form's file field. */
export const chosenFile = (form: HTMLFormElement, name = "file") => (form.elements.namedItem(name) as HTMLInputElement | null)?.files?.[0];
