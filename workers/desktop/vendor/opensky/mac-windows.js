// Upstream: saadkamal/opensky app/controls/window-mac.js at 750e35a77b5ab84864f2268a798d408f5f34c7a8 (MIT, see LICENSE).
// Changes: keeps only the window-list reader; the caller passes in koffi; window layers and ids are always
// returned; the AppKit hit test is replaced by a front-to-back search of this list (see lib/mac.js).
// Public window-server metadata only. No window titles, icons or thumbnails.
function createWindowList(ffi) {
  const lib = ffi.load("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices");
  const list = lib.func("void *CGWindowListCopyWindowInfo(uint32_t, uint32_t)");
  const count = lib.func("long CFArrayGetCount(void *)");
  const at = lib.func("void *CFArrayGetValueAtIndex(void *, long)");
  const get = lib.func("void *CFDictionaryGetValue(void *, void *)");
  const number = lib.func("bool CFNumberGetValue(void *, int, void *)");
  const rect = lib.func("bool CGRectMakeWithDictionaryRepresentation(void *, void *)");
  const text = lib.func("void *CFStringCreateWithCString(void *, const char *, uint32_t)");
  const release = lib.func("void CFRelease(void *)");
  const key = (name) => text(null, "kCGWindow" + name, 0x08000100);
  const owner = key("OwnerPID"),
    layer = key("Layer"),
    bounds = key("Bounds"),
    id = key("Number");
  const buffer = Buffer.alloc(32);
  function integer(info, k) {
    const value = get(info, k);
    return value && number(value, 3, buffer) ? buffer.readInt32LE(0) : null;
  }
  // From front to back. Ordinary windows are on layer 0. Menus, panels and the Dock are on others.
  return () => {
    const windows = list(1 | 16, 0); // Onscreen only, excluding desktop elements
    if (!windows) return [];
    try {
      const found = [];
      const length = count(windows);
      for (let i = 0; i < length; i++) {
        const info = at(windows, i);
        const box = get(info, bounds);
        if (!box || !rect(box, buffer)) continue;
        const [x, y, width, height] = [0, 8, 16, 24].map((offset) => buffer.readDoubleLE(offset));
        found.push({
          pid: integer(info, owner),
          layer: integer(info, layer),
          id: integer(info, id),
          frame: { x, y, width, height },
        });
      }
      return found;
    } finally {
      release(windows);
    }
  };
}
module.exports = { createWindowList };
