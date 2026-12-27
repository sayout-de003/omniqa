// Upstream: saadkamal/opensky app/native.js at 750e35a77b5ab84864f2268a798d408f5f34c7a8 (MIT, see LICENSE).
// Changes: macOS part only; adds the pointer position (from app/headless/capture.js); drops scrolling, idle
// detection and shortcut parsing, which lib/ does; the key table holds macOS codes only.
const { macKeys } = require("./mac-keys");

const keys = {
  enter: 36, tab: 48, space: 49, escape: 53, backspace: 51, delete: 117, left: 123, right: 124, down: 125, up: 126,
  home: 115, end: 119, pageup: 116, pagedown: 121, primary: 55, ctrl: 59, shift: 56, alt: 58, meta: 55,
  "-": 27, "=": 24, ",": 43, ".": 47, "/": 44, "[": 33, "]": 30,
};
[0, 11, 8, 2, 14, 3, 5, 4, 34, 38, 40, 37, 46, 45, 31, 35, 12, 15, 1, 17, 32, 9, 13, 7, 16, 6].forEach(
  (code, i) => (keys[String.fromCharCode(97 + i)] = code),
);
[29, 18, 19, 20, 21, 23, 22, 26, 28, 25].forEach((code, i) => (keys[i] = code));
const modifiers = { primary: 1 << 20, meta: 1 << 20, shift: 1 << 17, ctrl: 1 << 18, alt: 1 << 19 };

function createInput(ffi) {
  const lib = ffi.load("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices");
  const point = ffi.struct("OmniPoint", { x: "double", y: "double" });
  const mouse = lib.func("CGEventCreateMouseEvent", "void *", ["void *", "int", point, "int"]);
  const keyboard = lib.func("void *CGEventCreateKeyboardEvent(void *, uint16_t, bool)");
  const unicode = lib.func("void CGEventKeyboardSetUnicodeString(void *, unsigned long, const void *)");
  const flags = lib.func("void CGEventSetFlags(void *, uint64_t)");
  const field = lib.func("void CGEventSetIntegerValueField(void *, int, int64_t)");
  const post = lib.func("void CGEventPost(int, void *)");
  const release = lib.func("void CFRelease(void *)");
  const create = lib.func("void *CGEventCreate(void *)");
  const location = lib.func("CGEventGetLocation", point, ["void *"]);
  const find = macKeys(ffi);
  const emit = (e, place = 0) => {
    post(place, e);
    release(e);
  };
  const key = (code, down, mask) => {
    const e = keyboard(null, code, down);
    flags(e, mask);
    emit(e);
  };
  return {
    pointer() {
      const e = create(null);
      if (!e) throw Error("Cannot read the pointer.");
      try {
        return location(e);
      } finally {
        release(e);
      }
    },
    move: (p) => emit(mouse(null, 5, p, 0)),
    click(p, clickState = 1) {
      for (const type of [1, 2]) {
        const e = mouse(null, type, p, 0);
        field(e, 1, clickState);
        emit(e);
      }
    },
    // At most 20 UTF-16 units: one macOS event holds no more.
    type(text) {
      for (const down of [true, false]) {
        const e = keyboard(null, 0, down);
        flags(e, 0);
        unicode(e, text.length, Buffer.from(text, "utf16le"));
        emit(e, 1);
      }
    },
    press(parts) {
      const chord = [...parts];
      const last = chord.at(-1);
      const found = find(last, keys[last], chord);
      if (found?.shift && !chord.includes("shift")) chord.splice(-1, 0, "shift");
      const code = (k) => (found && k === last ? found.place : keys[k]);
      let mask = 0;
      const held = [];
      let releaseError;
      try {
        for (const k of chord) {
          const next = mask | (modifiers[k] || 0);
          key(code(k), true, next);
          mask = next;
          held.unshift(k);
        }
      } finally {
        for (const k of held) {
          mask &= ~(modifiers[k] || 0);
          try {
            key(code(k), false, mask);
          } catch (error) {
            // Attempt every remaining release without masking a failed press.
            releaseError ??= error;
          }
        }
      }
      if (releaseError) throw releaseError;
    },
  };
}
module.exports = { createInput };
