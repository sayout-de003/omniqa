// The OmniQA app: the dashboard of an OmniQA server in a window, and the tester that works on this computer.
//
// The page comes from a server, so it is not trusted with this computer. It can only ask for what is listed under
// "what the page may ask", only from the server's own address, and a person confirms in a system dialog, or picks with
// their own hands, whatever gives access to files, apps or Claude Code.
const { app, BrowserWindow, dialog, ipcMain, Menu, safeStorage, session, shell } = require("electron");
const { execFile } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { pathToFileURL } = require("node:url");
const { Agent } = require("./lib/agent");
const { androidHome, describe, simulators } = require("./lib/apps");
const claude = require("./lib/claude");
const { isOmniQA, originOf } = require("./lib/server");
const { Store } = require("./lib/store");

const RESOURCES = app.isPackaged ? process.resourcesPath : path.join(__dirname, "stage");
const AGENT = path.join(RESOURCES, "agent", process.platform === "win32" ? "omniqa-agent.exe" : "omniqa-agent");
const SETUP = pathToFileURL(path.join(__dirname, "setup", "index.html")).href;
const SELF_TEST = process.argv.find((a) => a.startsWith("--self-test="))?.slice("--self-test=".length);
if (SELF_TEST) app.setPath("userData", fs.mkdtempSync(path.join(app.getPath("temp"), "omniqa-self-test-")));

let window, store, agent;
let browser = { state: "missing", percent: 0, detail: "" };

// ---------------------------------------------------------------- the tester
const data = (...names) => path.join(app.getPath("userData"), ...names);
const mobileHome = () => data("mobile");

function environment() {
  const android = androidHome();
  return {
    ...process.env, PLAYWRIGHT_BROWSERS_PATH: data("browsers"),
    // Electron can work as Node.js, which the drivers for desktop and mobile apps need.
    OMNIQA_NODE: process.execPath, ELECTRON_RUN_AS_NODE: "1",
    OMNIQA_DESKTOP_DRIVER: path.join(RESOURCES, "driver", "main.js"), OMNIQA_MOBILE_HOME: mobileHome(),
    ...(android && { ANDROID_HOME: android }),
  };
}

function startAgent() {
  const paired = store.get("agent");
  const token = paired && store.open(paired.token);
  if (!paired) return agent.stop();
  if (!token) return agent.say("refused", "This computer has to be connected again.");
  agent.env = environment();
  const folders = store.get("folders").filter((f) => fs.existsSync(f)); // the agent refuses to start with one that is gone
  agent.start({ server: store.get("server"), name: paired.name, folders, desktop: store.get("desktop"), mobile: store.get("mobile") }, token);
}

/** The tests use a browser of their own, never the person's. It is downloaded once for each version of this app. */
let downloading = null;
function installBrowser() {
  if (store.get("browserFor") === app.getVersion() && fs.existsSync(data("browsers"))) browser = { state: "ready", percent: 100, detail: "" };
  if (browser.state === "ready") return Promise.resolve(true);
  downloading ??= new Promise((resolve) => {
    browser = { state: "downloading", percent: 0, detail: "" };
    changed();
    const child = execFile(AGENT, ["install-browser"], { env: environment(), windowsHide: true, maxBuffer: 1 << 26 }, (error, _out, err) => {
      downloading = null;
      browser = error ? { state: "failed", percent: 0, detail: err.trim().split("\n").at(-1)?.slice(0, 300) || "The download failed." } : { state: "ready", percent: 100, detail: "" };
      if (!error) store.set({ browserFor: app.getVersion() });
      changed();
      resolve(!error);
    });
    child.stdout.on("data", (text) => {
      const percent = Number(String(text).match(/(\d{1,3})%/g)?.at(-1)?.slice(0, -1));
      if (percent > browser.percent) {
        browser.percent = percent;
        changed();
      }
    });
  });
  return downloading;
}

async function begin() {
  if (store.get("agent") && (await installBrowser())) startAgent();
}

// ---------------------------------------------------------------- what the page may ask
function state() {
  return {
    version: app.getVersion(), platform: process.platform, computer: os.hostname().replace(/\.(local|lan)$/i, ""), server: store.get("server"), agentId: store.get("agent")?.id ?? null,
    agent: { state: agent.state, detail: agent.detail }, browser, folders: store.get("folders"), desktop: store.get("desktop"),
    mobile: store.get("mobile"), android: androidHome() !== null, ios: simulators(), claude: { connected: store.get("claude") !== null, keyId: store.get("claude")?.keyId ?? null },
  };
}
let pending = null;
function changed() {
  pending ??= setTimeout(() => {
    pending = null;
    if (window && !window.isDestroyed() && fromServer(window.webContents.mainFrame)) window.webContents.send("omniqa:changed", state());
  }, 100);
}

function fromServer(frame) {
  try {
    return !frame.parent && !!store.get("server") && new URL(frame.url).origin === store.get("server");
  } catch {
    return false;
  }
}
/** `who` decides which page may call. An error's message is shown to the person, so it says nothing internal. */
function answer(name, who, act) {
  ipcMain.handle(`omniqa:${name}`, async (event, ...given) => {
    if (!event.senderFrame || !who(event.senderFrame)) throw new Error("Not allowed here.");
    return act(...given);
  });
}
const text = (value, most = 200) => {
  if (typeof value !== "string" || !value.trim() || value.length > most) throw new Error("Something is missing.");
  return value;
};
async function agreed(message, detail, button) {
  const { response } = await dialog.showMessageBox(window, { type: "question", message, detail, buttons: [button, "Cancel"], defaultId: 1, cancelId: 1 });
  return response === 0;
}

function page(name, act) {
  answer(name, fromServer, act);
}

function listen() {
  page("state", () => state());
  page("pair", (given) => {
    const token = store.seal(text(given?.token));
    store.set({ agent: { id: text(given.id), name: text(given.name, 120), token } });
    void begin();
    return state();
  });
  page("unpair", () => {
    store.set({ agent: null, desktop: false, mobile: false, folders: [] });
    agent.stop();
    return state();
  });
  page("retry", () => {
    void begin();
    return state();
  });
  page("log", () => agent.lines.join("\n"));

  // Folders: only ones that a person picked in the system's own dialog, or dropped into the window.
  page("choose-folder", async () => {
    const { filePaths } = await dialog.showOpenDialog(window, { properties: ["openDirectory"], buttonLabel: "Share this folder" });
    return filePaths[0] ? share(filePaths[0]) : null;
  });
  page("remove-folder", (folder) => {
    store.set({ folders: store.get("folders").filter((f) => f !== folder) });
    startAgent();
    return state();
  });

  page("choose-app", async () => {
    const { filePaths } = await dialog.showOpenDialog(window, {
      properties: ["openFile"], defaultPath: process.platform === "darwin" ? "/Applications" : process.env.ProgramFiles,
      filters: [{ name: "Apps", extensions: [process.platform === "darwin" ? "app" : "exe"] }] });
    return filePaths[0] ? describe(filePaths[0]) : null;
  });
  page("dropped-app", (file) => describe(text(file, 4000)));

  page("allow", async (what, on) => {
    if (what !== "desktop" && what !== "mobile") throw new Error("Unknown setting.");
    if (on && what === "mobile") await prepareMobile();
    if (on && !store.get(what) && !(await agreed(
      what === "desktop" ? "Let OmniQA control apps on this computer?" : "Let OmniQA test on phones and simulators of this computer?",
      what === "desktop" ? "Tests then move the pointer and type, but only in the apps that you add in OmniQA. Move the mouse to stop a test."
        : "Tests install and remove the app under test. Use a test device or an emulator.", "Allow"))) return state();
    store.set({ [what]: on === true });
    startAgent();
    return state();
  });

  // Claude Code
  page("find-claude", async () => (await claude.find()) !== null);
  page("connect-claude", async (given) => {
    const key = text(given?.key), keyId = text(given.keyId);
    const file = await claude.find();
    if (!file) throw new Error("Claude Code was not found on this computer. Install it first.");
    if (!(await agreed("Connect your Claude Code to OmniQA?", "OmniQA is added to your Claude Code as a tool. Claude can then read your projects, add tests and start runs. What it reads goes to Anthropic under your own account.", "Connect"))) return null;
    const settings = data("claude.json");
    store.write(settings, JSON.stringify({ url: store.get("server"), key }));
    await claude.connect(file, AGENT, settings);
    store.set({ claude: { keyId } });
    return state();
  });
  page("disconnect-claude", async () => {
    await disconnectClaude();
    return state();
  });
  page("ask-claude", async (question, folder) => {
    text(question, 4000);
    const file = await claude.find();
    if (!file) throw new Error("Claude Code was not found on this computer. Install it first.");
    if (!store.get("asked")) {
      const { response, checkboxChecked } = await dialog.showMessageBox(window, { type: "question", message: "Open Claude Code with this question?", detail: question, buttons: ["Open", "Cancel"], defaultId: 0, cancelId: 1, checkboxLabel: "Do not ask again" });
      if (response !== 0) return false;
      if (checkboxChecked) store.set({ asked: true });
    }
    const own = data("claude-work");
    fs.mkdirSync(own, { recursive: true });
    await claude.open(app.getPath("userData"), { file, question, folder: store.get("folders").includes(folder) ? folder : own });
    return true;
  });

  // The first page, which belongs to this app
  answer("set-server", (frame) => frame.url.split("#")[0] === SETUP, async (typed) => {
    const origin = originOf(typed);
    if (!(await isOmniQA(origin))) throw new Error("There is no OmniQA at this address, or it cannot be reached.");
    if (origin !== store.get("server")) {
      if (store.get("claude")) await disconnectClaude();
      agent.stop();
      store.forget(origin);
    }
    void window.loadURL(origin);
  });
}

async function disconnectClaude() {
  const file = await claude.find();
  if (file) await claude.disconnect(file);
  fs.rmSync(data("claude.json"), { force: true });
  store.set({ claude: null });
}

function share(folder) {
  const real = fs.realpathSync(folder);
  if (!fs.statSync(real).isDirectory()) throw new Error("This is not a folder.");
  if ([app.getPath("home"), path.parse(real).root].includes(real)) throw new Error("Choose the folder of the project, not your whole home folder or disk.");
  store.set({ folders: [...new Set([...store.get("folders"), real])] });
  startAgent();
  return real;
}

/** Appium writes into its own folder, and an installed app must not change, so it works in a copy. */
async function prepareMobile() {
  if (androidHome() === null && !simulators()) throw new Error(process.platform === "darwin" ? "Neither the Android SDK nor Xcode was found. Install Android Studio for Android, or Xcode for iPhone simulators, and start it once."
    : "The Android SDK was not found. Install Android Studio and start it once.");
  const mark = path.join(mobileHome(), "version");
  if (fs.existsSync(mark) && fs.readFileSync(mark, "utf8") === app.getVersion()) return;
  await fs.promises.rm(mobileHome(), { recursive: true, force: true });
  await fs.promises.cp(path.join(RESOURCES, "mobile"), mobileHome(), { recursive: true, verbatimSymlinks: true });
  fs.writeFileSync(mark, app.getVersion());
}

// ---------------------------------------------------------------- the window
const outside = (url) => /^(https?|mailto):/i.test(url) && void shell.openExternal(url);

function openWindow() {
  window = new BrowserWindow({
    width: 1360, height: 900, minWidth: 760, minHeight: 560, title: "OmniQA", show: !SELF_TEST,
    webPreferences: { preload: path.join(__dirname, "preload.js"), contextIsolation: true, sandbox: true, nodeIntegration: false, partition: "persist:omniqa" },
  });
  const contents = window.webContents;
  contents.setWindowOpenHandler(({ url }) => {
    outside(url);
    return { action: "deny" };
  });
  // A company's sign-in page opens in this window and comes back. It gets nothing from this app: see fromServer.
  contents.on("will-navigate", (event) => {
    const to = event.url;
    if (to.startsWith("https://") || (store.get("server") && to.startsWith(`${store.get("server")}/`)) || to.split("#")[0] === SETUP) return;
    event.preventDefault();
  });
  contents.on("will-attach-webview", (event) => event.preventDefault());
  contents.on("did-fail-load", (_event, code, _reason, url, main) => {
    if (main && code !== -3 && !url.startsWith("file:")) void window.loadURL(`${SETUP}#offline`);
  });
  void window.loadURL(store.get("server") || SETUP);
}

function menu() {
  const mac = process.platform === "darwin";
  Menu.setApplicationMenu(Menu.buildFromTemplate([
    ...(mac ? [{ role: "appMenu" }] : []), { role: "editMenu" },
    { label: "View", submenu: [{ role: "reload" }, { label: "Back", accelerator: mac ? "Cmd+[" : "Alt+Left", click: () => window?.webContents.navigationHistory.goBack() }, { type: "separator" }, { role: "resetZoom" }, { role: "zoomIn" }, { role: "zoomOut" }, { role: "togglefullscreen" }] },
    { label: "OmniQA server", submenu: [{ label: "Open the start page", click: () => store.get("server") && void window?.loadURL(store.get("server")) }, { label: "Use another server…", click: () => void window?.loadURL(`${SETUP}#change`) }] },
    ...(mac ? [{ role: "windowMenu" }] : []),
  ]));
}

// ---------------------------------------------------------------- start and end
async function selfTest() {
  const ran = (file, args, options) => new Promise((resolve) => {
    const child = execFile(file, args, { timeout: 90_000, windowsHide: true, ...options }, (error, out, err) => resolve({ ok: !error, text: `${out}${err}` }));
    child.stdin.end(options?.input ?? "");
  });
  const env = environment();
  const node = { ...env, ELECTRON_RUN_AS_NODE: "1" };
  await new Promise((resolve) => (window.webContents.isLoading() ? window.webContents.once("did-finish-load", resolve) : resolve()));
  const driver = await ran(process.execPath, [env.OMNIQA_DESKTOP_DRIVER], { env: node, input: '{"id": 1, "op": "none"}\n' });
  const tester = await ran(AGENT, ["check-install"], { env });
  const checks = {
    agent: (await ran(AGENT, ["agent", "--help"], { env })).ok,
    tester: tester.ok,
    driver: driver.text.includes('"id":1'),
    mobile: fs.existsSync(path.join(RESOURCES, "mobile", "node_modules", "appium", "index.js")),
    page: await window.webContents.executeJavaScript("typeof window.omniqaDesktop?.setServer === 'function' && document.querySelector('form') !== null"),
  };
  fs.writeFileSync(SELF_TEST, JSON.stringify({ ...checks, driver_said: driver.text.slice(0, 500), tester_said: tester.text.slice(-1500) }, null, 1));
  app.exit(Object.values(checks).every(Boolean) ? 0 : 1);
}

if (!SELF_TEST && !app.requestSingleInstanceLock()) app.quit();
else
  app.whenReady().then(() => {
    store = new Store(app.getPath("userData"), safeStorage);
    if (!store.get("server")) {
      const built = require("./server.json").url;
      if (built) store.set({ server: originOf(built) });
    }
    agent = new Agent({ file: AGENT, env: environment() });
    agent.on("change", changed);
    const allowed = new Set(["clipboard-sanitized-write", "fullscreen"]);
    session.fromPartition("persist:omniqa").setPermissionRequestHandler((_contents, wanted, done) => done(allowed.has(wanted)));
    listen();
    menu();
    openWindow();
    if (SELF_TEST) void selfTest().catch((e) => (fs.writeFileSync(SELF_TEST, String(e)), app.exit(1)));
    else void begin();
  });
app.on("second-instance", () => {
  if (window?.isMinimized()) window.restore();
  window?.focus();
});
app.on("window-all-closed", () => app.quit());
// The tester closes its browser before this app is gone.
let leaving = false;
app.on("before-quit", (event) => {
  if (leaving || !agent?.child) return;
  event.preventDefault();
  leaving = true;
  agent.child.once("exit", () => app.quit());
  agent.stop();
});
