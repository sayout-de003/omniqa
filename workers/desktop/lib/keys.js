const { DriverError } = require("./errors");

const aliases = {
  control: "ctrl", cmd: "meta", command: "meta", super: "meta", win: "meta", option: "alt", controlormeta: "primary",
  return: "enter", esc: "escape", del: "delete", " ": "space", arrowleft: "left", arrowright: "right",
  arrowup: "up", arrowdown: "down",
};
const named = [
  "enter", "tab", "space", "escape", "backspace", "delete", "left", "right", "up", "down", "home", "end", "pageup",
  "pagedown", "-", "=", ",", ".", "/", "[", "]",
];
const modifiers = ["primary", "ctrl", "meta", "shift", "alt"];

// "Control+Shift+S" -> ["ctrl", "shift", "s"]. Accepts Playwright key names.
function parse(value) {
  const parts = String(value).split("+").map((k) => {
    const key = k.length === 1 ? k.toLowerCase() : k.trim().toLowerCase();
    return aliases[key] ?? key;
  });
  const last = parts.at(-1);
  if (
    parts.length > 4 ||
    !(named.includes(last) || /^[a-z0-9]$/.test(last)) ||
    parts.slice(0, -1).some((k) => !modifiers.includes(k))
  )
    throw new DriverError("unsupported", "This key or shortcut is not supported.");
  return parts;
}

// Shortcuts that the operating system takes, so they would act outside the app under test.
function reserved(platform, parts) {
  const mac = platform === "darwin";
  const primary = mac ? "meta" : "ctrl";
  const mods = new Set(parts.slice(0, -1).map((k) => (k === "primary" ? primary : k)));
  const key = parts.at(-1);
  if (!mac)
    return mods.has("meta") || (mods.has("alt") && ["tab", "escape", "space"].includes(key)) ||
      (mods.has("ctrl") && key === "escape") || (mods.has("ctrl") && mods.has("alt"));
  return (
    (mods.has("meta") && ["tab", "space"].includes(key)) ||
    (mods.has("meta") && mods.has("alt") && key === "escape") ||
    (mods.has("meta") && mods.has("shift") && ["3", "4", "5", "q"].includes(key)) ||
    (mods.has("meta") && mods.has("ctrl")) ||
    (mods.has("ctrl") && ["up", "down", "left", "right", "space"].includes(key))
  );
}

// At most `size` UTF-16 units each, never splitting a visible character unless it is longer than that.
function chunks(text, size = 18) {
  const out = [];
  let held = "";
  for (const { segment } of new Intl.Segmenter("und", { granularity: "grapheme" }).segment(text))
    for (const piece of segment.length > size ? segment : [segment]) {
      if (held.length + piece.length > size) {
        out.push(held);
        held = "";
      }
      held += piece;
    }
  if (held) out.push(held);
  return out;
}
module.exports = { parse, reserved, chunks };
