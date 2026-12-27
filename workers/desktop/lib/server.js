const { createInterface } = require("node:readline");

const OPS = ["init", "launch", "snapshot", "hover", "click", "fill", "press", "capture", "status", "quit"];

/**
 * JSON lines: {"id": 1, "op": "click", ...} -> {"id": 1, "ok": true, "result": {...}}
 *                                           or {"id": 1, "ok": false, "error": {"code", "message"}}
 * Requests run one after the other, except `stop`, which is handled the moment it is read. Closed input means that
 * the worker is gone: stop and end the apps.
 */
function serve(driver, input, output, exit) {
  const reply = (value) => output.write(JSON.stringify(value) + "\n");
  let queue = Promise.resolve();
  const run = async (request) => {
    const { id, op, ...params } = request;
    try {
      if (!OPS.includes(op)) throw Object.assign(Error("Unknown request."), { code: "unsupported" });
      reply({ id, ok: true, result: await driver[op](params) });
    } catch (error) {
      reply({ id, ok: false, error: { code: error.code ?? "helper_failed", message: error.message } });
    }
    if (op === "quit") exit();
  };
  const lines = createInterface({ input });
  lines.on("line", (line) => {
    let request;
    try {
      request = JSON.parse(line);
    } catch {
      return reply({ id: null, ok: false, error: { code: "unsupported", message: "Not JSON." } });
    }
    if (request.op === "stop") return reply({ id: request.id, ok: true, result: driver.stop(request.reason) });
    queue = queue.then(() => run(request));
  });
  lines.on("close", () => {
    driver.stop("The worker went away.");
    queue = queue.then(() => driver.quit()).finally(exit);
  });
}
module.exports = { serve };
