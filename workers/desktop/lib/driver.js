const childProcess = require("node:child_process");
const { DriverError } = require("./errors");
const { chunks, parse, reserved } = require("./keys");

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const center = (c) => ({ x: Math.round(c.x + c.width / 2), y: Math.round(c.y + c.height / 2) });
const samePlace = (a, b) =>
  a.role === b.role && a.name === b.name && ["x", "y", "width", "height"].every((k) => Math.abs(a[k] - b[k]) < 2);
// What an app under test may see of this computer's environment. The worker's own settings are not in here.
const PASSED = /^(PATH|HOME|USER|LOGNAME|LANG|LC_\w+|TZ|SHELL|TMPDIR|TEMP|TMP|DISPLAY|XAUTHORITY|DBUS_SESSION_BUS_ADDRESS|XDG_\w+|SYSTEMROOT|WINDIR|SYSTEMDRIVE|USERPROFILE|USERNAME|APPDATA|LOCALAPPDATA|PROGRAMDATA|PROGRAMFILES.*|COMSPEC|PATHEXT|GTK_\w+|QT_\w+)$/i;

/**
 * Policy boundary of desktop testing.
 *
 * Input only ever goes to processes this driver started from the allowed list, and their children. An instance of
 * the same app that the person already had open is not touched. Directly before every pointer press, key and piece
 * of text, `guard` checks that nobody asked to stop, that the pointer is where the driver left it, that the app is
 * in front, and that the app owns the window at the point.
 */
class Driver {
  constructor({ backend, platform = process.platform, spawn = childProcess.spawn, env = process.env, settle = 40 }) {
    Object.assign(this, { backend, platform, spawn, settle, allowed: null, apps: [], stopped: null, last: null });
    this.env = Object.fromEntries(Object.entries(env).filter(([k]) => PASSED.test(k)));
  }

  // Takes effect at once, also in the middle of another request, and cannot be undone.
  stop(reason = "Stopped.", code = "stopped") {
    this.stopped ??= new DriverError(code, reason);
    return {};
  }

  async init({ allowed_apps: allowed }) {
    if (this.allowed) throw new DriverError("not_allowed", "The allowed apps are already set.");
    if (!Array.isArray(allowed) || !allowed.length || allowed.some((a) => typeof a !== "string" || !a))
      throw new DriverError("not_allowed", "This environment allows no desktop apps.");
    await this.backend.check();
    this.allowed = new Set(allowed);
    return { platform: this.platform };
  }

  async launch({ app, timeout = 30000 }) {
    this.alive();
    if (!this.allowed?.has(app)) throw new DriverError("not_allowed", `${app} is not on the list of allowed apps.`);
    const file = await this.backend.resolve(app);
    if (!file) throw new DriverError("not_installed", `${app} is not installed on this computer.`);
    const child = this.spawn(file, [], {
      env: this.env, stdio: ["ignore", "ignore", "pipe"], detached: this.platform !== "win32", shell: false,
    });
    const entry = { app, child, pid: child.pid, running: true, exit_code: null, signal: null, stderr: "" };
    this.apps.push(entry);
    child.stderr?.on("data", (d) => (entry.stderr = (entry.stderr + d).slice(-4000)));
    child.once("error", () => (entry.running = false));
    child.once("exit", (code, signal) => Object.assign(entry, { running: false, exit_code: code, signal }));
    for (const until = Date.now() + timeout; ; await wait(200)) {
      this.alive();
      if (!entry.running) throw this.exited();
      const pids = await this.pids();
      if (pids.includes((await this.backend.front())?.pid) && (await this.backend.snapshot(pids))) return this.status();
      if (Date.now() > until) throw new DriverError("no_window", `${app} did not show a window in time.`);
      await this.backend.activate(pids);
    }
  }

  alive() {
    if (this.stopped) throw this.stopped;
  }
  exited() {
    const { app, exit_code: code, signal } = this.apps.at(-1);
    return new DriverError(code || signal ? "app_crashed" : "app_exited", `${app} ended (${signal ?? "exit code " + code}).`);
  }
  async pids() {
    if (!this.apps.length) throw new DriverError("no_app", "Start an app first.");
    const roots = this.apps.filter((a) => a.running).map((a) => a.pid);
    if (!roots.length) throw this.exited();
    return this.backend.tree(roots);
  }

  async guard(point) {
    this.alive();
    const at = await this.backend.pointer();
    if (this.last && (Math.abs(at.x - this.last.x) > 3 || Math.abs(at.y - this.last.y) > 3)) {
      this.stop("Somebody moved the mouse, so the test stopped.", "human_override");
      throw this.stopped;
    }
    this.last ??= at;
    const pids = await this.pids();
    if (!pids.includes((await this.backend.front())?.pid))
      throw new DriverError("not_in_front", "The app under test is not in front.");
    if (point && !pids.includes(await this.backend.ownerAt(point)))
      throw new DriverError("obscured", "Another window covers this place, or it is outside the app.");
    this.alive();
  }

  async raise() {
    this.alive();
    const pids = await this.pids();
    for (let i = 0; i < 15; i++) {
      if (pids.includes((await this.backend.front())?.pid)) return;
      await this.backend.activate(pids);
      await wait(100);
    }
    throw new DriverError("not_in_front", "The app under test could not be brought to the front.");
  }

  async snapshot() {
    this.alive();
    const pids = await this.pids();
    const [front, tree] = [await this.backend.front(), await this.backend.snapshot(pids)];
    if (!tree) throw new DriverError("no_window", "The app shows no window that can be read.");
    const own = pids.includes(front?.pid);
    return { ...tree, window: own ? { title: front.title, ...front.frame } : null };
  }

  async point({ control, at }) {
    if (at) {
      const { window } = await this.snapshot();
      if (!window) throw new DriverError("not_in_front", "The app under test is not in front.");
      return { x: Math.round(window.x + at.x), y: Math.round(window.y + at.y) };
    }
    const live = (await this.snapshot()).controls.find((c) => c.id === control?.id);
    if (!live || !samePlace(live, control)) throw new DriverError("stale", "The control changed or moved.");
    if (!live.enabled) throw new DriverError("disabled", "The control is disabled.");
    return center(live);
  }
  async moveTo(point) {
    await this.guard(point);
    await this.backend.move(point);
    this.last = await this.backend.pointer();
    await wait(this.settle);
  }

  async hover(target) {
    await this.raise();
    await this.moveTo(await this.point(target));
    return {};
  }
  async click({ count = 1, ...target }) {
    if (!Number.isInteger(count) || count < 1 || count > 10) throw new DriverError("unsupported", "Click 1 to 10 times.");
    await this.raise();
    const point = await this.point(target);
    await this.moveTo(point);
    for (let i = 1; i <= count; i++) {
      await this.guard(point);
      await this.backend.click(point, i);
    }
    return {};
  }
  async fill({ text, ...target }) {
    if (typeof text !== "string") throw new DriverError("unsupported", "Text is missing.");
    await this.click(target);
    await wait(this.settle);
    const focused = (await this.snapshot()).controls.filter((c) => c.focused && c.role !== "window");
    if (target.control && focused.length && !focused.some((c) => c.id === target.control.id))
      throw new DriverError("stale", "The field did not take the keyboard.");
    await this.key(["primary", "a"]);
    await this.key(["backspace"]);
    for (const piece of chunks(text)) {
      await this.guard();
      await this.backend.type(piece);
    }
    return {};
  }
  async key(parts) {
    await this.guard();
    await this.backend.press(parts);
  }
  async press({ key }) {
    const parts = parse(key);
    if (reserved(this.platform, parts))
      throw new DriverError("not_allowed", "The operating system takes this shortcut, so it would act outside the app.");
    await this.raise();
    await this.key(parts);
    return {};
  }

  async capture() {
    this.alive();
    const pids = await this.pids();
    const front = await this.backend.front();
    if (!pids.includes(front?.pid)) throw new DriverError("not_in_front", "The app under test is not in front.");
    return { png: (await this.backend.capture(front)).toString("base64") };
  }

  status() {
    return {
      stopped: this.stopped?.code ?? null,
      apps: this.apps.map(({ app, pid, running, exit_code, signal, stderr }) => ({
        app, pid, running, exit_code, signal, crashed: !running && !!(exit_code || signal), stderr,
      })),
    };
  }

  // Ends only what this driver started.
  async quit() {
    this.stop("The session ended.");
    for (const { child, running, pid } of this.apps) {
      if (!running) continue;
      try {
        if (this.platform === "win32") childProcess.execFileSync("taskkill", ["/pid", String(pid), "/t", "/f"], { stdio: "ignore" });
        else process.kill(-pid, "SIGTERM");
      } catch {
        child.kill();
      }
    }
    for (let i = 0; i < 20 && this.apps.some((a) => a.running); i++) await wait(100);
    for (const { running, pid } of this.apps)
      if (running && this.platform !== "win32")
        try {
          process.kill(-pid, "SIGKILL");
        } catch {
          // It ended meanwhile.
        }
    this.backend.close();
    return {};
  }
}
module.exports = { Driver };
