/** Turns what a person does on the live picture into inputs of the API. Shapes follow LiveInput in packages/contracts. */
export type LiveInput = {
  kind: "click" | "move" | "wheel" | "text" | "key" | "back" | "reload" | "goto";
  x?: number; y?: number; dx?: number; dy?: number; count?: number; button?: "left" | "right" | "middle"; text?: string;
};

const NAMES: Record<string, string> = { " ": "Space" };
const IGNORED = new Set(["Control", "Shift", "Alt", "Meta", "AltGraph", "CapsLock", "Dead", "Process", "Unidentified", "Fn"]);
type Key = { key: string; ctrlKey: boolean; metaKey: boolean; altKey: boolean; shiftKey: boolean };

/** Null for keys that mean nothing alone, and for paste, which arrives as an event of its own. */
export function keyInput(e: Key): LiveInput | null {
  if (IGNORED.has(e.key)) return null;
  const command = e.ctrlKey || e.metaKey;
  if (command && e.key.toLowerCase() === "v") return null;
  if ([...e.key].length === 1 && !command) return { kind: "text", text: e.key };
  const held = [command && "ControlOrMeta", e.altKey && "Alt", e.shiftKey && "Shift"].filter(Boolean);
  return { kind: "key", text: [...held, NAMES[e.key] ?? e.key].join("+") };
}

const share = (v: number) => Math.min(1, Math.max(0, v));
/** Where in the picture, from 0 to 1. */
export function place(e: { clientX: number; clientY: number }, box: { left: number; top: number; width: number; height: number }) {
  return { x: box.width ? share((e.clientX - box.left) / box.width) : 0, y: box.height ? share((e.clientY - box.top) / box.height) : 0 };
}

const within = (v: number) => Math.min(5000, Math.max(-5000, v));
/** Adds an input to those that wait. Moves replace each other, and wheel turns and typed text add up. */
export function queued(waiting: LiveInput[], next: LiveInput): LiveInput[] {
  const last = waiting.at(-1);
  if (last?.kind === next.kind) {
    const rest = waiting.slice(0, -1);
    if (next.kind === "move") return [...rest, next];
    if (next.kind === "wheel") return [...rest, { ...next, dx: within((last.dx ?? 0) + (next.dx ?? 0)), dy: within((last.dy ?? 0) + (next.dy ?? 0)) }];
    if (next.kind === "text" && (last.text ?? "").length + (next.text ?? "").length <= 2000) return [...rest, { kind: "text", text: `${last.text}${next.text}` }];
  }
  return [...waiting, next];
}
