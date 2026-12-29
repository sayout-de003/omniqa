// Collects what goes into the app beside Electron: the tester (built by PyInstaller) and the drivers. Run after them.
const fs = require("node:fs");
const path = require("node:path");

const root = path.join(__dirname, "../../..");
const stage = path.join(__dirname, "../stage");
const parts = [
  { from: "apps/desktop/agent/dist/omniqa-agent", to: "agent" },
  { from: "workers/desktop", to: "driver", only: ["main.js", "package.json", "lib", "vendor", "build", "node_modules"], optional: ["build", "node_modules"] },
  { from: "workers/mobile", to: "mobile", only: ["package.json", "node_modules"] },
];
fs.rmSync(stage, { recursive: true, force: true });
for (const { from, to, only, optional = [] } of parts) {
  for (const name of only ?? ["."]) {
    const source = path.join(root, from, name);
    if (!fs.existsSync(source)) {
      if (optional.includes(name)) continue;
      throw new Error(`${source} is missing. See docs/DESKTOP_APP.md.`);
    }
    fs.cpSync(source, path.join(stage, to, name), { recursive: true, verbatimSymlinks: true });
  }
}
const windows = process.platform === "win32";
if (windows && !fs.existsSync(path.join(stage, "driver/build/omniqa-desktop-helper.exe"))) throw new Error("Build the Windows helper first.");
if (process.platform === "darwin" && !fs.existsSync(path.join(stage, "driver/node_modules/koffi"))) throw new Error("Run npm install in workers/desktop first.");
console.log("staged", fs.readdirSync(stage).join(", "));
