const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { PassThrough } = require("node:stream");
const { test } = require("node:test");
const { Agent, argumentsOf } = require("../lib/agent");
const { androidHome, describe, simulators } = require("../lib/apps");
const claude = require("../lib/claude");
const { isOmniQA, originOf } = require("../lib/server");
const { Store } = require("../lib/store");

const folder = (t) => {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "omniqa-app-")));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
};
const soon = () => new Promise((resolve) => setImmediate(resolve));

test("a server address is https, or this computer", () => {
  assert.equal(originOf(" omniqa.example.com/projects "), "https://omniqa.example.com");
  assert.equal(originOf("http://localhost:5273/"), "http://localhost:5273");
  for (const bad of ["http://omniqa.example.com", "file:///etc", "https://me:secret@omniqa.example.com", ""]) assert.throws(() => originOf(bad));
});

test("only an OmniQA is accepted as a server", async () => {
  const says = (body, ok = false) => isOmniQA("https://x.example", async () => ({ ok, json: async () => body }));
  assert.equal(await says({ error: { code: "not_authenticated" } }), true);
  assert.equal(await says({ organizations: [] }, true), true);
  assert.equal(await says({ hello: 1 }, true), false);
  assert.equal(await isOmniQA("https://x.example", async () => { throw new Error("offline"); }), false);
});

test("secrets are stored sealed, and another server gets nothing", (t) => {
  const dir = folder(t);
  const safe = { isEncryptionAvailable: () => true, encryptString: (s) => Buffer.from([...s].reverse().join("")), decryptString: (b) => [...b.toString()].reverse().join("") };
  const store = new Store(dir, safe);
  store.set({ server: "https://a.example", agent: { id: "a1", name: "Mac", token: store.seal("oqa_secret") }, folders: ["/code"], browserFor: "1" });
  assert.ok(!fs.readFileSync(path.join(dir, "settings.json"), "utf8").includes("oqa_secret"));
  const again = new Store(dir, safe);
  assert.equal(again.open(again.get("agent").token), "oqa_secret");
  again.forget("https://b.example");
  assert.deepEqual([again.get("server"), again.get("agent"), again.get("folders"), again.get("browserFor")], ["https://b.example", null, [], "1"]);
  assert.throws(() => new Store(dir, { isEncryptionAvailable: () => false }).seal("x"));
});

test("a dropped file must be a program of this computer", (t) => {
  const dir = folder(t);
  fs.mkdirSync(path.join(dir, "Notes.app"));
  fs.writeFileSync(path.join(dir, "Notes.exe"), "");
  fs.writeFileSync(path.join(dir, "Notes.dmg"), "");
  assert.deepEqual(describe(path.join(dir, "Notes.app"), "darwin"), { path: path.join(dir, "Notes.app"), name: "Notes", kind: "desktop" });
  assert.equal(describe(path.join(dir, "Notes.exe"), "win32").name, "Notes");
  assert.throws(() => describe(path.join(dir, "Notes.dmg"), "darwin"), /\.dmg/);
  assert.throws(() => describe(path.join(dir, "Notes.app"), "win32"), /\.exe/);
  assert.throws(() => describe(path.join(dir, "gone.app"), "darwin"), /does not exist/);
});

test("phones need the tools of their makers", () => {
  assert.equal(androidHome("darwin", { HOME: "/h" }, (f) => f === path.join("/h", "Library", "Android", "sdk", "platform-tools", "adb")), path.join("/h", "Library", "Android", "sdk"));
  assert.equal(androidHome("darwin", { HOME: "/h" }, () => false), null);
  assert.equal(simulators("darwin", () => true), true);
  assert.equal(simulators("win32", () => true), false);
});

test("a question for Claude never acts as code", () => {
  const given = { file: "/bin/claude", folder: "/my 'code'", question: "test it'; rm -rf ~ #\u001b[2J" };
  const unix = claude.script("darwin", given);
  assert.ok(unix.includes(`cd '/my '\\''code'\\''' || exit 1`));
  assert.ok(unix.includes(`exec '/bin/claude' 'test it'\\''; rm -rf ~ # [2J'`));
  assert.ok(claude.script("darwin", { ...given, question: "--dangerously-skip-permissions" }).includes("'Please: --dangerously-skip-permissions'"));
  const windows = claude.script("win32", { file: "C:\\claude.exe", folder: "C:\\x", question: "a' ; calc \u2019 $(calc) `n \"b\"\nline" });
  const asked = windows.trimEnd().split("\r\n").at(-1).replace("& 'C:\\claude.exe' ", "");
  assert.match(asked, /^'[^'"$`\u2018-\u201f]*'$/);
});

function fakes() {
  const children = [], timers = [];
  const start = (file, args, options) => {
    const child = Object.assign(new EventEmitter(), { stdin: new PassThrough(), stdout: new PassThrough(), stderr: new PassThrough(), args, options, kill: (s) => (child.killed = s) });
    children.push(child);
    return child;
  };
  const agent = new Agent({ file: "omniqa-agent", env: { A: "1" }, start, later: (act, ms) => (timers.push({ act, ms }), timers.length) });
  return { agent, children, timers };
}
const options = { server: "https://omniqa.example.com", name: "Mac", folders: ["/code"], desktop: true };

test("the tester gets its token through the environment only", async () => {
  const { agent, children } = fakes();
  agent.start(options, "oqa_secret");
  assert.deepEqual(children[0].args, ["agent", "--with-app", "--name", "Mac", "--api-url", "https://omniqa.example.com", "--path", "/code", "--desktop"]);
  assert.deepEqual(argumentsOf(options), children[0].args);
  assert.equal(children[0].options.env.OMNIQA_AGENT_TOKEN, "oqa_secret");
  children[0].stdout.write("Agent connected to https://omniqa.example.com\n");
  await soon();
  assert.equal(agent.state, "running");
});

test("new permissions start it again, a crash too, and stopping does not", () => {
  const { agent, children, timers } = fakes();
  agent.start(options, "t");
  agent.start({ ...options, desktop: false }, "t");
  assert.equal(children.length, 1, "one at a time");
  children[0].emit("exit", 0, null);
  assert.equal(children.length, 2);
  assert.ok(!children[1].args.includes("--desktop"));
  children[1].emit("exit", 1, null);
  assert.equal(agent.state, "failed");
  timers.at(-1).act();
  assert.equal(children.length, 3);
  agent.stop();
  children[2].emit("exit", 0, null);
  assert.equal(agent.state, "off");
  assert.equal(children.length, 3);
});

test("a computer that was removed in OmniQA is not tried again", async () => {
  const { agent, children, timers } = fakes();
  agent.start(options, "t");
  children[0].stderr.write("The API rejected this worker's token\n");
  await soon();
  const before = timers.length;
  children[0].emit("exit", 1, null);
  assert.equal(agent.state, "refused");
  assert.equal(timers.length, before);
});
