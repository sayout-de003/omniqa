// Needs the Accessibility and Screen Recording permissions for the program that starts the worker.
const fs = require("node:fs/promises");
const os = require("node:os");
const path = require("node:path");
const { DriverError } = require("./errors");
const { exec } = require("./exec");
const { lookup } = require("./linux");

function create(env = process.env) {
  const ffi = require("koffi");
  const { createReader } = require("../vendor/opensky/mac-ax");
  const { createInput } = require("../vendor/opensky/mac-input");
  const { createWindowList } = require("../vendor/opensky/mac-windows");
  const reader = createReader(ffi);
  const input = createInput(ffi);
  const list = createWindowList(ffi);
  const inside = ({ frame: f }, { x, y }) => x >= f.x && y >= f.y && x < f.x + f.width && y < f.y + f.height;
  return {
    async check() {
      if (!reader.trusted())
        throw new DriverError("permission", "Allow Accessibility for this program in System Settings > Privacy & Security.");
    },
    async front() {
      const window = list().find((w) => w.layer === 0);
      if (!window || !reader.frontmost(window.pid)) return null;
      return { pid: window.pid, window: String(window.id), title: "", frame: window.frame };
    },
    // Counts windows that let clicks through as well. That can only refuse a click, never misdirect one.
    ownerAt: async (point) => list().find((w) => inside(w, point))?.pid ?? null,
    pointer: async () => input.pointer(),
    snapshot: async (pids) => {
      const found = pids.map((pid) => reader.snapshot(pid)).filter(Boolean);
      if (!found.length) return null;
      return { controls: found.flatMap((s) => s.controls), truncated: found.some((s) => s.truncated) };
    },
    activate: async (pids) => {
      const window = list().find((w) => w.layer === 0 && pids.includes(w.pid));
      if (window) reader.raise(window.pid);
    },
    async tree(roots) {
      const rows = String(await exec("/bin/ps", ["-axo", "pid=,ppid="])).trim().split("\n").map((r) => r.trim().split(/\s+/).map(Number));
      const all = new Set(roots);
      for (let before = 0; before !== all.size; ) {
        before = all.size;
        for (const [pid, parent] of rows) if (all.has(parent)) all.add(pid);
      }
      return [...all];
    },
    move: async (point) => input.move(point),
    click: async (point, nth) => input.click(point, nth),
    type: async (text) => input.type(text),
    press: async (parts) => input.press(parts),
    // Only the app's own window, whatever else is on the screen.
    async capture({ window }) {
      const dir = await fs.mkdtemp(path.join(os.tmpdir(), "omniqa-capture-"));
      try {
        const file = path.join(dir, "w.png");
        await exec("/usr/sbin/screencapture", ["-x", "-o", "-l", window, "-t", "png", file]);
        return await fs.readFile(file);
      } catch (error) {
        if (error.code !== "ENOENT") throw error;
        throw new DriverError("permission", "Allow Screen Recording for this program in System Settings > Privacy & Security.");
      } finally {
        await fs.rm(dir, { recursive: true, force: true });
      }
    },
    // An app is started through its executable, which gives a process of our own to watch.
    async resolve(app) {
      let bundle = null;
      if (path.isAbsolute(app)) {
        if (!app.endsWith(".app")) return lookup(app);
        bundle = app;
      } else if (/^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$/.test(app)) {
        bundle = String(await exec("/usr/bin/mdfind", [`kMDItemCFBundleIdentifier == "${app}"`])).split("\n")[0] || null;
      } else if (!app.includes("/")) {
        const places = ["/Applications", path.join(env.HOME ?? "", "Applications"), "/System/Applications"];
        for (const place of places) {
          const candidate = path.join(place, app + ".app");
          if (await fs.stat(candidate).then(() => true, () => false)) {
            bundle = candidate;
            break;
          }
        }
      }
      if (!bundle) return null;
      const plist = path.join(bundle, "Contents/Info.plist");
      const name = String(await exec("/usr/bin/plutil", ["-extract", "CFBundleExecutable", "raw", "-o", "-", plist])).trim();
      return name && !name.includes("/") ? path.join(bundle, "Contents/MacOS", name) : null;
    },
    close() {},
  };
}
module.exports = { create };
