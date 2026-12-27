const fs = require("node:fs");
const path = require("node:path");
const { DriverError } = require("./errors");
const { Helper } = require("./helper");
const { lookup } = require("./linux");

const codes = {
  enter: 13, tab: 9, space: 32, escape: 27, backspace: 8, delete: 46, left: 37, up: 38, right: 39, down: 40, home: 36,
  end: 35, pageup: 33, pagedown: 34, primary: 17, ctrl: 17, shift: 16, alt: 18, "-": 189, "=": 187, ",": 188,
  ".": 190, "/": 191, "[": 219, "]": 221,
};
const code = (key) => codes[key] ?? key.toUpperCase().charCodeAt(0);

function create(env = process.env) {
  const file = path.join(__dirname, "../build/omniqa-desktop-helper.exe");
  const helper = new Helper(file, [], { SystemRoot: env.SystemRoot, WINDIR: env.SystemRoot }, "The Windows helper stopped.");
  return {
    async check() {
      if (!fs.existsSync(file))
        throw new DriverError("permission", "Build the Windows helper first: npm run build-windows-helper");
      await helper.call("check", {}, 20000);
    },
    front: () => helper.call("front"),
    ownerAt: ({ x, y }) => helper.call("owner_at", { x, y }),
    pointer: () => helper.call("pointer"),
    snapshot: (pids) => helper.call("snapshot", { pids }),
    activate: (pids) => helper.call("activate", { pids }),
    tree: (roots) => helper.call("tree", { pids: roots }),
    move: ({ x, y }) => helper.call("move", { x, y }),
    click: () => helper.call("click"),
    type: (text) => helper.call("type", { text }),
    press: (parts) => helper.call("press", { codes: parts.map(code) }),
    capture: async ({ frame }) => Buffer.from(await helper.call("capture", frame), "base64"),
    resolve: (app) => lookup(app, env.Path ?? env.PATH, ".exe"),
    close: () => helper.close(),
  };
}
module.exports = { create };
