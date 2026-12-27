const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const { PassThrough } = require("node:stream");
const { test } = require("node:test");
const { Driver } = require("../lib/driver");
const { chunks, parse, reserved } = require("../lib/keys");
const { serve } = require("../lib/server");

const save = { id: "a", role: "button", name: "Save", enabled: true, focused: false, x: 10, y: 10, width: 80, height: 20 };
const field = { ...save, id: "b", role: "textbox", name: "Name", y: 50 };

// A pretend desktop: the app under test is process 100, everything else is somebody else's.
async function setup({ launch = true, ...changes } = {}) {
  const input = [];
  const at = { x: 0, y: 0 };
  const desk = {
    check: async () => {}, resolve: async () => "/bin/app", tree: async (roots) => roots, activate: async () => {},
    front: async () => ({ pid: 100, window: "1", title: "App", frame: { x: 0, y: 0, width: 200, height: 200 } }),
    ownerAt: async () => 100, pointer: async () => ({ ...at }),
    snapshot: async () => ({ controls: [save, field], truncated: false }),
    move: async (p) => void (Object.assign(at, p), input.push("move")), click: async () => void input.push("click"),
    type: async (t) => void input.push("type:" + t), press: async (k) => void input.push("press:" + k.join("+")),
    capture: async () => Buffer.from("png"), close() {}, ...changes,
  };
  const child = Object.assign(new EventEmitter(), { pid: 100, stderr: new PassThrough(), kill() {} });
  const started = [];
  const spawn = (file, args, options) => (started.push({ file, options }), child);
  const driver = new Driver({ backend: desk, platform: "linux", spawn, settle: 0, env: { PATH: "/bin", OMNIQA_TOKEN: "x" } });
  await driver.init({ allowed_apps: ["app"] });
  if (launch) await driver.launch({ app: "app" });
  return { driver, desk, input, at, child, started };
}
const code = (expected) => (error) => assert.equal(error.code, expected) ?? true;

test("clicks and types in the app it started", async () => {
  const { driver, input, started } = await setup();
  await driver.click({ control: save, count: 2 });
  await driver.fill({ control: field, text: "Zoë" });
  assert.deepEqual(input, ["move", "click", "click", "move", "click", "press:primary+a", "press:backspace", "type:Zoë"]);
  assert.deepEqual(started[0].options.env, { PATH: "/bin" });
});

test("starts only allowed apps, and the list cannot be changed later", async () => {
  const { driver, started } = await setup({ launch: false });
  await assert.rejects(driver.launch({ app: "terminal" }), code("not_allowed"));
  await assert.rejects(driver.init({ allowed_apps: ["terminal"] }), code("not_allowed"));
  assert.equal(started.length, 0);
});

test("sends nothing while another app is in front or covers the place", async () => {
  const other = { pid: 7, window: "9", title: "Mail", frame: { x: 0, y: 0, width: 9, height: 9 } };
  const { driver, desk, input } = await setup();
  desk.ownerAt = async () => 7;
  await assert.rejects(driver.click({ control: save }), code("obscured"));
  desk.ownerAt = async () => 100;
  desk.front = async () => other;
  await assert.rejects(driver.press({ key: "Enter" }), code("not_in_front"));
  await assert.rejects(driver.click({ control: save }), code("not_in_front"));
  await assert.rejects(driver.capture(), code("not_in_front"));
  assert.deepEqual(input, []);
});

test("checks again between the pieces of a long text", async () => {
  const { driver, desk, input } = await setup();
  const front = desk.front;
  desk.type = async (t) => {
    input.push("type:" + t);
    desk.front = async () => ({ ...(await front()), pid: 7 });
  };
  await assert.rejects(driver.fill({ control: field, text: "x".repeat(60) }), code("not_in_front"));
  assert.equal(input.filter((i) => i.startsWith("type:")).length, 1);
});

test("a person who moves the mouse ends the session for good", async () => {
  const { driver, input, at } = await setup();
  await driver.click({ control: save });
  at.x += 50;
  await assert.rejects(driver.click({ control: save }), code("human_override"));
  await assert.rejects(driver.press({ key: "Enter" }), code("human_override"));
  assert.equal(input.filter((i) => i === "click").length, 1);
});

test("refuses a control that moved, changed or is disabled", async () => {
  const { driver, desk, input } = await setup();
  await assert.rejects(driver.click({ control: { ...save, name: "Delete" } }), code("stale"));
  await assert.rejects(driver.click({ control: { ...save, y: 90 } }), code("stale"));
  desk.snapshot = async () => ({ controls: [{ ...save, enabled: false }], truncated: false });
  await assert.rejects(driver.click({ control: save }), code("disabled"));
  assert.deepEqual(input, []);
});

test("tells a crash from a normal end", async () => {
  const one = await setup();
  one.child.emit("exit", null, "SIGSEGV");
  await assert.rejects(one.driver.click({ control: save }), code("app_crashed"));
  assert.equal(one.driver.status().apps[0].crashed, true);
  const two = await setup();
  two.child.emit("exit", 0, null);
  await assert.rejects(two.driver.snapshot(), code("app_exited"));
});

test("shortcuts of the operating system are refused", async () => {
  const { driver, input } = await setup();
  for (const key of ["Alt+Tab", "Meta+L", "Control+Alt+Delete", "Control+Escape"])
    await assert.rejects(driver.press({ key }), code("not_allowed"));
  await assert.rejects(driver.press({ key: "F13" }), code("unsupported"));
  assert.deepEqual(input, []);
  for (const key of ["Meta+Tab", "ControlOrMeta+Space", "Meta+Shift+Q", "Control+ArrowUp"])
    assert.equal(reserved("darwin", parse(key)), true, key);
  assert.equal(reserved("darwin", parse("Meta+S")), false);
});

test("text is split without breaking characters", () => {
  const text = "a👩‍👩‍👧b".repeat(9);
  assert.equal(chunks(text).join(""), text);
  assert.ok(chunks(text).every((c) => c.length <= 18 && !/[\ud800-\udbff]$/.test(c)));
});

test("stop is obeyed while another request is still running", async () => {
  const { driver, desk, input } = await setup();
  const [stdin, stdout, replies] = [new PassThrough(), new PassThrough(), []];
  stdout.on("data", (d) => replies.push(...String(d).trim().split("\n").map((l) => JSON.parse(l))));
  let release;
  desk.move = () => new Promise((resolve) => (release = resolve));
  serve(driver, stdin, stdout, () => {});
  const until = async (done) => {
    for (let i = 0; i < 200 && !done(); i++) await new Promise((r) => setTimeout(r, 5));
    assert.ok(done());
  };
  stdin.write(JSON.stringify({ id: 1, op: "click", control: save }) + "\n");
  await until(() => release);
  stdin.write(JSON.stringify({ id: 2, op: "stop" }) + "\n" + JSON.stringify({ id: 3, op: "constructor" }) + "\n");
  await until(() => replies.length);
  assert.equal(replies[0].id, 2);
  release();
  await until(() => replies.length === 3);
  assert.equal(replies[1].error.code, "stopped");
  assert.equal(replies[2].error.code, "unsupported");
  assert.deepEqual(input, []);
});
