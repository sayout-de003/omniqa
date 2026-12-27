// X11 only. Needs python3-dbus, python3-xlib, at-spi2-core, xdotool, ffmpeg and a window manager.
const fs = require("node:fs");
const path = require("node:path");
const { DriverError } = require("./errors");
const { exec } = require("./exec");
const { Helper } = require("./helper");

const xkeys = {
  enter: "Return", tab: "Tab", space: "space", escape: "Escape", backspace: "BackSpace", delete: "Delete",
  left: "Left", right: "Right", up: "Up", down: "Down", home: "Home", end: "End", pageup: "Prior", pagedown: "Next",
  "-": "minus", "=": "equal", ",": "comma", ".": "period", "/": "slash", "[": "bracketleft", "]": "bracketright",
  primary: "ctrl",
};

function create(env = process.env) {
  const helper = new Helper(
    "/usr/bin/python3", ["-I", "-B", path.join(__dirname, "../vendor/opensky/linux-helper.py")], env,
    "Desktop testing on Linux needs an X11 session with python3-dbus, python3-xlib and at-spi2-core.",
  );
  return {
    async check() {
      if (env.WAYLAND_DISPLAY && !env.DISPLAY)
        throw new DriverError("permission", "Desktop testing on Linux needs an X11 session.");
      await helper.call("check");
      await exec("xdotool", ["version"], { env });
    },
    front: () => helper.call("front"),
    ownerAt: ({ x, y }) => helper.call("owner_at", { x, y }),
    pointer: () => helper.call("pointer"),
    snapshot: (pids) => helper.call("snapshot", { pids }),
    async activate(pids) {
      const window = await helper.call("window_of", { pids });
      if (window) await exec("xdotool", ["windowactivate", window], { env });
    },
    async tree(roots) {
      const all = new Set(roots);
      const parents = [];
      for (const pid of fs.readdirSync("/proc").filter((n) => /^\d+$/.test(n))) {
        try {
          // The name in parentheses may itself contain spaces and parentheses.
          const stat = fs.readFileSync(`/proc/${pid}/stat`, "utf8");
          parents.push([Number(pid), Number(stat.slice(stat.lastIndexOf(")") + 2).split(" ")[1])]);
        } catch {
          // It ended meanwhile.
        }
      }
      for (let before = 0; before !== all.size; ) {
        before = all.size;
        for (const [pid, parent] of parents) if (all.has(parent)) all.add(pid);
      }
      return [...all];
    },
    move: ({ x, y }) => exec("xdotool", ["mousemove", String(x), String(y)], { env }),
    click: () => exec("xdotool", ["click", "1"], { env }),
    type: (text) => exec("xdotool", ["type", "--delay", "4", "--file", "-"], { env, input: text }),
    press: (parts) => exec("xdotool", ["key", "--delay", "0", parts.map((k) => xkeys[k] ?? k).join("+")], { env }),
    // Follows upstream app/headless/capture.js.
    async capture({ frame }) {
      const { width, height } = await screenSize(env);
      const x = Math.max(0, frame.x), y = Math.max(0, frame.y);
      const w = Math.min(width, frame.x + frame.width) - x, h = Math.min(height, frame.y + frame.height) - y;
      if (w < 1 || h < 1) throw new DriverError("helper_failed", "The window is outside the screen.");
      return exec("ffmpeg", [
        "-loglevel", "error", "-f", "x11grab", "-draw_mouse", "0", "-video_size", `${w}x${h}`, "-i",
        `${env.DISPLAY}+${x},${y}`, "-frames:v", "1", "-c:v", "png", "-f", "image2pipe", "-",
      ], { env });
    },
    resolve: (app) => lookup(app, env.PATH),
    close: () => helper.close(),
  };
}
async function screenSize(env) {
  const [width, height] = String(await exec("xdotool", ["getdisplaygeometry"], { env })).trim().split(/\s+/).map(Number);
  return { width, height };
}
function lookup(app, search = "", extension = "") {
  const candidates = path.isAbsolute(app)
    ? [app]
    : /[\\/]/.test(app) ? [] : search.split(path.delimiter).filter(Boolean).map((dir) => path.join(dir, app));
  for (const file of candidates.flatMap((c) => (extension && !c.toLowerCase().endsWith(extension) ? [c + extension] : [c])))
    try {
      fs.accessSync(file, fs.constants.X_OK);
      if (fs.statSync(file).isFile()) return file;
    } catch {
      // Not here.
    }
  return null;
}
module.exports = { create, lookup };
