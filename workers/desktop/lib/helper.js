const { spawn } = require("node:child_process");
const { createInterface } = require("node:readline");
const { DriverError } = require("./errors");

// A native helper that answers one JSON line per request. An app that hangs can block the accessibility API for
// good, so a request that takes too long ends the helper and the next one starts another.
class Helper {
  constructor(file, args, env, hint) {
    Object.assign(this, { file, args, env, hint, next: 1, waiting: new Map() });
  }

  start() {
    const child = spawn(this.file, this.args, { env: this.env, stdio: ["pipe", "pipe", "pipe"], windowsHide: true });
    let stderr = "";
    child.stderr.on("data", (d) => (stderr = (stderr + d).slice(-500)));
    const gone = () => {
      if (this.child === child) this.child = null;
      for (const { reject } of this.waiting.values())
        reject(new DriverError("helper_failed", `${this.hint} ${stderr.trim().split("\n").at(-1) ?? ""}`.trim()));
      this.waiting.clear();
    };
    child.once("error", gone);
    child.once("exit", gone);
    child.stdin.on("error", () => {});
    createInterface({ input: child.stdout }).on("line", (line) => {
      let reply;
      try {
        reply = JSON.parse(line);
      } catch {
        return;
      }
      const wait = this.waiting.get(reply.id);
      this.waiting.delete(reply.id);
      if (reply.ok) wait?.resolve(reply.result);
      else wait?.reject(new DriverError("helper_failed", `The desktop helper failed (${reply.error}).`));
    });
    this.child = child;
  }

  call(op, params = {}, timeout = 8000) {
    if (!this.child) this.start();
    const id = this.next++;
    const child = this.child;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => child.kill("SIGKILL"), timeout);
      const settle = (fn) => (value) => (clearTimeout(timer), fn(value));
      this.waiting.set(id, { resolve: settle(resolve), reject: settle(reject) });
      child.stdin.write(JSON.stringify({ id, op, ...params }) + "\n");
    });
  }

  close() {
    this.child?.kill();
  }
}
module.exports = { Helper };
