// The person's own Claude Code. This app finds it, tells it about OmniQA once, and opens it in a terminal. It never signs
// anybody in, never sees the sign-in, and never runs Claude in the background.
const { execFile, spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");

const NAME = "omniqa";

function places(platform, env) {
  const home = env.HOME ?? env.USERPROFILE ?? "";
  return platform === "win32"
    ? [path.win32.join(home, ".local", "bin", "claude.exe"), path.win32.join(env.APPDATA ?? home, "npm", "claude.cmd")]
    : [`${home}/.local/bin/claude`, `${home}/.claude/local/claude`, "/opt/homebrew/bin/claude", "/usr/local/bin/claude"];
}

const run = (file, args, options = {}) =>
  new Promise((resolve) => {
    const child = execFile(file, args, { timeout: 30_000, windowsHide: true, ...options }, (error, stdout, stderr) =>
      resolve({ ok: !error, text: `${stdout}\n${stderr}`.trim() }));
    child.stdin?.end();
  });

/** An app that was not started from a terminal does not know the terminal's PATH, so the usual places come first. */
async function find(platform = process.platform, env = process.env) {
  const known = places(platform, env).find((f) => fs.existsSync(f));
  if (known) return known;
  const asked = platform === "win32"
    ? await run("where.exe", ["claude"])
    : await run(env.SHELL && path.isAbsolute(env.SHELL) ? env.SHELL : "/bin/zsh", ["-ilc", "command -v claude"], { timeout: 8000 });
  return asked.text.split(/\r?\n/).map((l) => l.trim())
    .find((l) => path.isAbsolute(l) && /[\\/]claude(\.exe|\.cmd)?$/i.test(l) && fs.existsSync(l)) ?? null;
}

const quoted = (s) => `"${s}"`;

/** Runs `claude` with fixed arguments. A .cmd file only runs through cmd.exe, which needs its own quoting. */
function claude(file, args) {
  if (!/\.cmd$/i.test(file)) return run(file, args);
  if ([file, ...args].some((a) => /["%&|<>^!\r\n]/.test(a))) return Promise.resolve({ ok: false, text: "The folder of this app has characters that Windows cannot pass on." });
  return run("cmd.exe", ["/d", "/s", "/c", `"${[file, ...args].map(quoted).join(" ")}"`], { windowsVerbatimArguments: true });
}

/** `settings` is a private file with the key, so the key is neither in Claude's configuration nor in any argument. */
async function connect(file, agent, settings) {
  await claude(file, ["mcp", "remove", "--scope", "user", NAME]); // an older connection, if there is one
  const added = await claude(file, ["mcp", "add", "--scope", "user", NAME, "--", agent, "mcp", "--settings", settings]);
  if (!added.ok) throw new Error(`Claude Code did not accept the connection. ${added.text.split("\n").at(-1).slice(0, 200)}`);
}

const disconnect = (file) => claude(file, ["mcp", "remove", "--scope", "user", NAME]);

// ---------------------------------------------------------------- opening it with a question
const inShell = (s) => `'${s.replaceAll("'", `'\\''`)}'`;

/** A script for the terminal. The question can come from a web page, so nothing in it may act as code. */
function script(platform, { file, folder, question }) {
  // eslint-disable-next-line no-control-regex
  const plain = question.replace(/[\u0000-\u0008\u000b-\u001f\u007f-\u009f]/g, " ").slice(0, 4000);
  // A question that starts with a dash would be read as an option.
  const text = /^\s*[-/!]/.test(plain) ? `Please: ${plain}` : plain;
  if (platform !== "win32")
    return `#!/bin/zsh -il\ncd ${inShell(folder)} || exit 1\nclear\nexec ${inShell(file)} ${inShell(text)}\n`;
  // Windows hands arguments on as one line, and PowerShell also takes curly quotes for quotes: neither may appear.
  const one = text.replace(/\s+/g, " ").replace(/["'\u2018-\u201f]/g, "\u00b4").replace(/[%&|<>^`$\\]/g, " ");
  const literal = (s) => `'${s.replace(/['\u2018-\u201b]/g, "$&$&")}'`;
  return `\ufeffSet-Location -LiteralPath ${literal(folder)}\r\n& ${literal(file)} ${literal(one)}\r\n`;
}

function open(dir, options, platform = process.platform) {
  const mac = platform !== "win32";
  const at = path.join(dir, mac ? "ask-claude.command" : "ask-claude.ps1");
  fs.writeFileSync(at, script(platform, options), { mode: 0o700 });
  fs.chmodSync(at, 0o700);
  const child = mac
    ? spawn("/usr/bin/open", ["-a", "Terminal", at], { stdio: "ignore" })
    : spawn("cmd.exe", ["/d", "/s", "/c", `"start "Claude Code" powershell.exe -NoLogo -NoExit -ExecutionPolicy Bypass -File "${at}""`],
        { stdio: "ignore", windowsVerbatimArguments: true, windowsHide: true });
  return new Promise((resolve, reject) => {
    child.once("error", () => reject(new Error("The terminal did not open.")));
    child.once("exit", (code) => (code ? reject(new Error("The terminal did not open.")) : resolve()));
  });
}

module.exports = { find, connect, disconnect, open, script, places };
