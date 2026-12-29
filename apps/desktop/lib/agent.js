// The program that does the testing: the same local agent as `omniqa agent`, started and stopped with this app.
const { spawn } = require("node:child_process");
const { EventEmitter } = require("node:events");
const { createInterface } = require("node:readline");

const LINES = 200;
const PATIENCE = [2, 5, 15, 30, 60]; // seconds before it is started again

/** Arguments of the agent. Everything here was chosen by the person at this computer. */
function argumentsOf({ server, name, folders = [], desktop = false, mobile = false }) {
  return ["agent", "--with-app", "--name", name, "--api-url", server,
    ...folders.flatMap((f) => ["--path", f]), ...(desktop ? ["--desktop"] : []), ...(mobile ? ["--mobile"] : [])];
}

class Agent extends EventEmitter {
  constructor({ file, env, start = spawn, later = setTimeout }) {
    super();
    Object.assign(this, { file, env, start_: start, later, state: "off", detail: "", lines: [], child: null, failures: 0, wanted: null });
  }

  say(state, detail = "") {
    Object.assign(this, { state, detail });
    this.emit("change");
  }

  /** Also with other folders or permissions than before. A test that is running now is then cancelled, and the server
   *  repeats it. */
  start(options, token) {
    this.wanted = { options, token };
    clearTimeout(this.timer);
    if (!this.child) return this.run();
    this.restart = true;
    this.end();
  }

  run() {
    const { options, token } = this.wanted;
    this.say("starting");
    // The token goes through the environment: arguments are visible to every program on this computer.
    const child = this.start_(this.file, argumentsOf(options), {
      env: { ...this.env, OMNIQA_AGENT_TOKEN: token }, stdio: ["pipe", "pipe", "pipe"], windowsHide: true,
    });
    this.child = child;
    const began = Date.now();
    let refused = false;
    const read = (line) => {
      this.lines = [...this.lines, line].slice(-LINES);
      if (/rejected this worker's token/.test(line)) refused = true;
      if (/^Agent connected to|worker_started/.test(line) && this.child === child) this.say("running");
    };
    for (const s of [child.stdout, child.stderr]) createInterface({ input: s }).on("line", read);
    child.stdin.on("error", () => {});
    let over = false;
    const ended = (reason) => {
      if (over) return;
      over = true;
      if (this.child === child) this.child = null;
      if (!this.wanted) return this.say("off");
      if (this.restart) {
        this.restart = false;
        return this.run();
      }
      if (refused) {
        this.wanted = null;
        return this.say("refused", "This computer was removed in OmniQA. Connect it again.");
      }
      this.failures = Date.now() - began > 60_000 ? 0 : this.failures + 1;
      const seconds = PATIENCE[Math.min(this.failures, PATIENCE.length - 1)];
      this.say("failed", `The tester stopped (${reason}). It starts again in ${seconds} seconds.`);
      this.timer = this.later(() => this.wanted && !this.child && this.run(), seconds * 1000);
    };
    child.once("error", (e) => ended(e.code ?? "it could not start"));
    child.once("exit", (code, signal) => ended(signal ?? `code ${code}`));
  }

  stop() {
    this.wanted = null;
    this.restart = false;
    clearTimeout(this.timer);
    if (this.child) this.end();
    else this.say("off");
  }

  /** Closing its input asks it to close the browser and leave. */
  end() {
    const child = this.child;
    child.stdin.end();
    const timer = this.later(() => child.kill("SIGKILL"), 10_000);
    child.once("exit", () => clearTimeout(timer));
  }
}

module.exports = { Agent, argumentsOf };
