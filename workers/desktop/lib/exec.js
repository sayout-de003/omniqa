const { execFile } = require("node:child_process");
const { DriverError } = require("./errors");

// Resolves with stdout as a Buffer. `input` goes to stdin, so typed text never appears in the process list.
function exec(file, args, { input, env } = {}) {
  return new Promise((resolve, reject) => {
    const child = execFile(
      file, args, { encoding: "buffer", timeout: 15000, maxBuffer: 64 * 1024 * 1024, env },
      (error, out) => {
        if (!error) return resolve(out);
        reject(new DriverError("helper_failed", error.code === "ENOENT" ? `Install ${file}.` : `${file} failed.`));
      },
    );
    child.stdin.on("error", () => {});
    child.stdin.end(input ?? "");
  });
}
module.exports = { exec };
